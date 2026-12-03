"""Shared terminal-formation constraints and strategy-independent assessment.

Search inputs contain reviewed, derived combat profiles, never account metadata
or device handles. Unknown mechanisms remain attached to the prepared problem.
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field

from .battle_solver import _require, _rotate


@dataclass(frozen=True)
class SearchProblem:
    profiles: list
    tiles: dict
    devices: set
    paths: dict
    spawns: list
    mechanics: dict
    capacity: int
    horizon: float
    enemy_attributes: dict = field(default_factory=dict)
    move_multiplier: float | None = None
    initial_cost: float | None = None
    cost_increase_time: float | None = None
    route_waits: dict = field(default_factory=dict)
    fragment_starts: dict = field(default_factory=dict)


def opening_spawn_eta(problem, spawn):
    """Conservative wave-0 fragment-0 arrival lower bound; never sums across fragments."""
    if spawn.get('wave') != 0 or spawn.get('fragment') != 0:
        return None
    if problem.move_multiplier is None or problem.move_multiplier <= 0:
        return None
    attrs = problem.enemy_attributes.get(spawn['enemy_id'], {})
    speed = attrs.get('moveSpeed')
    if type(speed) not in (int, float) or not math.isfinite(speed) or speed <= 0:
        return None
    path = problem.paths.get(spawn['route_index'])
    if not path or not path.get('terminal'):
        return None
    dist = max(0, len(path['terminal']) - 1)
    wait = problem.route_waits.get(spawn['route_index'], 0.0)
    return spawn.get('pre_delay', 0.0) + wait + dist / (speed * problem.move_multiplier)


def passive_dp_budget(problem, eta, *, margin=2.0):
    """Passive DP available by eta minus deployment margin, ignoring DP skills."""
    if eta is None or problem.initial_cost is None:
        return None
    step = problem.cost_increase_time if problem.cost_increase_time and problem.cost_increase_time > 0 else 1.0
    return problem.initial_cost + max(0.0, eta - margin) / step


@dataclass(frozen=True)
class Placement:
    profile_index: int
    point: tuple[int, int]
    facing: str
    role: str


@dataclass(frozen=True)
class Formation:
    placements: tuple[Placement, ...]
    retire_dp: bool = False


def _profile_row(profile, tiles=None, point=None):
    """Return tile-specific combat evaluation when the tile has a modeled effect."""
    if tiles is not None and point is not None and point in tiles:
        return profile.get('tile_rows', {}).get(tiles[point]['tile_key'], profile['row'])
    return profile['row']


def _blocker_stalled(profile, enemy_id, *, row=None):
    """True when modeled combat shows this blocker cannot kill the enemy in the horizon."""
    row = profile['row'] if row is None else row
    matchup = next((m for m in row['matchups'] if m['enemy_id'] == enemy_id), None)
    if matchup is not None:
        return matchup.get('duel', {}).get('kill_time') is None
    return row['behavior'].get('damage_type') == 'healing'


def required_normal_fire_targets(problem, blockers):
    """Map routes needing independent normal fire to the cells that fire must reach.

    A crossing heavy enemy can consume a defender's entire block capacity, and
    an enemy the blocker cannot kill within the horizon can hold block capacity
    indefinitely. Without a shared blocking/kill-time simulation, do not credit
    that defender with holding the stream alone: unblockable and heavy-saturated
    streams need independent normal fire near the goal, while a stalled blocker
    needs independent normal fire on its blocking tile. This is a coverage
    constraint, not a claim that the fire kills enemies before they arrive.
    """
    heavy_saturated = {point for profile, point in blockers if any(
        problem.mechanics[s['enemy_id']].get('block_cost', 1)
        >= profile['row']['block_count_skill']
        and point in problem.paths[s['route_index']]['cells']
        for s in problem.spawns)}
    stalled = {point for profile, point in blockers if any(
        problem.mechanics[s['enemy_id']].get('block_cost', 1) > 0
        and _blocker_stalled(profile, s['enemy_id'], row=_profile_row(profile, problem.tiles, point))
        and point in problem.paths[s['route_index']]['cells']
        for s in problem.spawns)}
    goal_routes, stalled_by_route = set(), {}
    for s in problem.spawns:
        route = s['route_index']
        terminal3 = set(problem.paths[route]['terminal'][-3:])
        if (problem.mechanics[s['enemy_id']].get('block_cost', 1) == 0
                or heavy_saturated & terminal3):
            goal_routes.add(route)
        stalled_here = stalled & terminal3
        if stalled_here:
            stalled_by_route.setdefault(route, set()).update(stalled_here)
    return {route: (set(problem.paths[route]['terminal'][-2:])
                    if route in goal_routes else set(stalled_by_route[route]))
            for route in goal_routes | set(stalled_by_route)}


def required_normal_fire_routes(problem, blockers):
    return set(required_normal_fire_targets(problem, blockers))


def matrix_contact_damage(problem, profile, point, facing, route, enemy_id):
    """Conditional ordinary damage during visible, unblocked matrix passage.

    Each separate range contact loses a full initial attack interval. No skill,
    field absorption, talent RNG, slowdown or blocking time is invented. Target
    competition and exact within-tile movement still need device validation.
    """
    if not profile['row']['behavior'].get('normal_attack', True):
        return 0
    matchup = next((m for m in profile['row']['matchups'] if m['enemy_id'] == enemy_id), {})
    per_attack = matchup.get('normal_attack_damage', 0)
    attrs = problem.enemy_attributes.get(enemy_id, {})
    speed, multiplier = attrs.get('moveSpeed'), problem.move_multiplier
    interval = profile['row']['attack_interval_normal']
    _require(all(type(n) in (int, float) and math.isfinite(n) and n > 0
                 for n in (speed, multiplier, interval)), 'Matrix contact needs known movement and attack intervals')
    footprint = _footprint(profile, point, facing)
    runs, length = [], 0
    for cell in problem.paths[route]['terminal']:
        if cell in footprint:
            length += 1
        elif length:
            runs.append(length)
            length = 0
    if length:
        runs.append(length)
    hits = sum(max(0, math.ceil(length / (speed * multiplier * interval)) - 1) for length in runs)
    return hits * per_attack


def _can_hit_route(profile, path, *, normal_only=False):
    behavior = profile['row']['behavior']
    if path.get('motion', 'WALK') == 'FLY':
        return bool(behavior.get('normal_attack', True) and behavior.get('air_target_normal', False)
                    if normal_only else behavior.get('air_target_skill', False))
    return bool(behavior.get('normal_attack', True)) if normal_only else True


def normal_fire_deficits(problem, selected, fire_routes, *, targets=None):
    """Independent geometric cover plus a finite-contact floor for matrix leaks."""
    deficits = {}
    for route in sorted(fire_routes):
        target_cells = (targets[route] if targets is not None and route in targets
                        else set(problem.paths[route]['terminal'][-2:]))
        cover = any(_can_hit_route(p, problem.paths[route], normal_only=True)
                    and _footprint(p, cell, direction) & target_cells
                    for p, cell, direction in selected)
        matrices = {s['enemy_id'] for s in problem.spawns if s['route_index'] == route
                    and problem.mechanics[s['enemy_id']].get('kind') == 'matrix'}
        remaining = {}
        for eid in sorted(matrices):
            hp = problem.enemy_attributes[eid]['maxHp']
            damage = sum(matrix_contact_damage(problem, p, cell, direction, route, eid)
                         for p, cell, direction in selected)
            if damage < hp:
                remaining[eid] = hp - damage
        if not cover or remaining:
            deficits[route] = {'coverage_missing': not cover, 'matrix_damage_missing': remaining}
    return deficits


def _is_normal_healer(behavior):
    return behavior.get('damage_type_normal', behavior['damage_type']) == 'healing'


def _is_ramp_permanent_healer(behavior):
    return (behavior['damage_type'] == 'healing'
            and not _is_normal_healer(behavior)
            and bool(behavior.get('permanent_after_activations')))


def _is_dp_profile(profile):
    behavior = profile['row']['behavior']
    return behavior['mode'] == 'cost' or bool(behavior.get('generates_dp', False))


def assess_formation(problem, formation):
    """Common admission and heuristic metrics, independent of strategy scores."""
    _require(type(formation.retire_dp) is bool
             and 0 < len(formation.placements) <= problem.capacity + int(formation.retire_dp),
             'Invalid formation size')
    selected, used, occupied = [], set(), set(problem.devices)
    for item in formation.placements:
        _require(type(item.profile_index) is int and 0 <= item.profile_index < len(problem.profiles),
                 'Unknown formation profile')
        p = problem.profiles[item.profile_index]
        _require(item.facing in ('Right', 'Down', 'Left', 'Up'), 'Invalid formation facing')
        _require(item.role in ('blocker', 'damage', 'healer', 'dp'), 'Invalid formation role')
        _require(item.point in problem.tiles and item.point not in occupied
                 and problem.tiles[item.point]['buildable'] in (p['position_type'], 'ALL'),
                 'Illegal or overlapping formation placement')
        _require(p['oper']['name'] not in used, 'Duplicate formation operator')
        behavior = p['row']['behavior']
        if item.role == 'blocker':
            _require(p['position_type'] == 'MELEE' and behavior.get('ground_block', True)
                     and p['row']['block_count_normal'] >= 1 and p['row']['block_count_skill'] >= 2
                     and behavior['mode'] != 'cost', 'Unsupported blocker profile')
        elif item.role == 'healer':
            _require(_is_normal_healer(behavior) or _is_ramp_permanent_healer(behavior),
                     'Unsupported healer profile')
        elif item.role == 'damage':
            _require(behavior['damage_type'] != 'healing'
                     and behavior.get('damage_type_normal') != 'healing'
                     and behavior['mode'] != 'cost',
                     'Unsupported damage profile')
        else:
            _require(behavior['mode'] == 'cost' or behavior.get('generates_dp', False),
                     'Unsupported DP profile')
        selected.append((p, item))
        occupied.add(item.point)
        used.add(p['oper']['name'])
    _require(not formation.retire_dp or (len(formation.placements) == problem.capacity + 1
             and sum(item.role == 'dp' for _, item in selected) == 1),
             'Opening DP retirement requires exactly one extra DP unit')
    normal_healers = [(p, item) for p, item in selected
                      if item.role == 'healer' and _is_normal_healer(p['row']['behavior'])]
    normal_heal = set().union(*(_footprint(p, item.point, item.facing) for p, item in normal_healers))
    heal = set().union(*(_footprint(p, item.point, item.facing)
                         for p, item in selected if item.role == 'healer'))
    requirements = []
    for p, item in selected:
        if item.role == 'blocker':
            need = blocker_healing_need(p, item.point, problem.paths, problem.spawns)
            requirements.append(dict(need, name=p['oper']['name'], location=list(item.point)))
            if need['required']:
                _require(need.get('healable', True), 'Unhealable blocker lacks sufficient self-healing')
                _require(item.point in normal_heal, 'Blocker lacks normal healing coverage')
        elif item.role == 'damage':
            _require(bool(normal_healers) and item.point in heal, 'Damage placement lacks normal healing coverage')
    fire_targets = required_normal_fire_targets(problem, [
        (p, item.point) for p, item in selected if item.role == 'blocker'])
    fire_routes = set(fire_targets)
    for spawn in problem.spawns:
        route = problem.paths[spawn['route_index']]
        if problem.mechanics[spawn['enemy_id']].get('block_cost', 1) > 0:
            _require(any(item.role == 'blocker' and item.point in route['terminal'][-3:]
                         for _, item in selected), 'Blockable final approach lacks a blocker')
        if spawn['route_index'] in fire_routes:
            _require(any(item.role == 'damage' and _can_hit_route(p, route, normal_only=True)
                         and _footprint(p, item.point, item.facing) & fire_targets[spawn['route_index']]
                         for p, item in selected), 'Exposed final approach lacks independent normal DPS')
    deficits = normal_fire_deficits(problem, [
        (p, item.point, item.facing) for p, item in selected if item.role == 'damage'],
        fire_routes, targets=fire_targets)
    _require(not deficits, 'Exposed matrix stream lacks finite-contact normal damage: ' + str(deficits))
    rates, controls = {}, {}
    for r, path in sorted(problem.paths.items()):
        terminal = set(path['terminal'][-4:])
        route_spawns = [s for s in problem.spawns if s['route_index'] == r]
        count = sum(s['count'] for s in route_spawns)
        value = control = 0
        for p, item in selected:
            is_persistent_combat_dp = (item.role == 'dp' and not formation.retire_dp
                                       and p['row']['behavior']['mode'] != 'cost')
            if item.role not in ('damage', 'blocker') and not is_persistent_combat_dp:
                continue
            contact = (len(_footprint(p, item.point, item.facing) & terminal)
                       if _can_hit_route(p, path, normal_only=True) else 0)
            contact += .35 * (len(_footprint(p, item.point, item.facing, skill=True, tiles=problem.tiles) & terminal)
                              if _can_hit_route(p, path, normal_only=False) else 0)
            row = _profile_row(p, problem.tiles, item.point)
            value += sum(s['count'] * _damage_rate(p, s['enemy_id'], problem.horizon, row=row)
                         for s in route_spawns) * contact / max(1, count)
            by_enemy = {m['enemy_id']: m for m in row['matchups']}
            control += sum(s['count'] * by_enemy.get(s['enemy_id'], {}).get('rotation', {}).get(
                'effects', {}).get('movement_delay_equivalent_seconds', 0)
                for s in route_spawns) * contact / (max(1, count) * problem.horizon)
        rates[str(r)] = round(value, 6)
        controls[str(r)] = round(control, 6)
    return {'objective_version': 2, 'kind': 'terminal_contact_heuristic',
            'required_normal_fire_routes': sorted(fire_routes),
            'route_damage_scores': rates, 'minimum_route_damage_score': min(rates.values(), default=0),
            'total_route_damage_score': round(sum(rates.values()), 6),
            'route_control_contact_scores': controls,
            'total_control_contact_score': round(sum(controls.values()), 6),
            'deployment_cost': sum(p['cost'] for p, _ in selected)}, requirements


def objective(metrics):
    return (metrics['minimum_route_damage_score'], metrics['total_route_damage_score'],
            metrics['total_control_contact_score'],
            -metrics['deployment_cost'])


def blocker_healing_need(profile, point, paths, spawns):
    """Do not equate nonzero regeneration with surviving modeled pressure.

    Use only the evaluator's reviewed incoming-damage scenarios and routes the
    unit actually intercepts. Other attacks, control and shared healing remain
    unknown; absence of this particular shortfall is not a survival proof.
    """
    enemies = {s['enemy_id'] for s in spawns if tuple(point) in paths[s['route_index']]['terminal']}
    pressure = max((m.get('max_stacks_incoming_physical_dps', 0)
                    for m in profile['row']['matchups'] if m['enemy_id'] in enemies), default=0)
    recovery = profile['row']['self_heal_per_second_skill']
    return {'required': recovery <= 0 or pressure > recovery,
            'healable': profile['row']['behavior'].get('healable', True),
            'self_heal_per_second_skill': recovery, 'modeled_peak_physical_dps': pressure}


def _footprint(profile, point, facing, *, skill=False, tiles=None):
    if skill and profile['row']['behavior'].get('global_skill_range') and tiles is not None:
        return set(tiles)
    offsets = profile['skill_offsets' if skill else 'normal_offsets']
    return {(point[0] + dx, point[1] + dy) for dx, dy in
            (_rotate(offset, facing) for offset in offsets)}


def _damage_rate(profile, eid, horizon, *, row=None):
    row = profile['row'] if row is None else row
    m = next((m for m in row['matchups'] if m['enemy_id'] == eid), None)
    if m is None:
        return 0
    duel = m['duel']
    finite = duel['damage'] / ((duel['kill_time'] if duel['kill_time'] is not None else horizon)
                              + row['attack_interval_normal'])
    return .5 * finite + .5 * m['rotation']['average_dps']


def terminal_formation(problem, decisions):
    profiles, tiles, devices = problem.profiles, problem.tiles, problem.devices
    paths, spawns, mechanics = problem.paths, problem.spawns, problem.mechanics
    horizon, capacity = problem.horizon, problem.capacity
    selected, occupied, used = [], set(devices), set()

    fp_cache = {}

    def footprint(profile, point, facing, *, skill=False):
        key = (id(profile), point, facing, skill)
        cached = fp_cache.get(key)
        if cached is None:
            cached = _footprint(profile, point, facing, skill=skill, tiles=tiles)
            fp_cache[key] = cached
        return cached

    def available(profile):
        return profile['oper']['name'] not in used

    def choose(profile, point, facing, role):
        selected.append({'profile': profile, 'point': point, 'facing': facing, 'role': role})
        occupied.add(point)
        used.add(profile['oper']['name'])

    def candidates(pool):
        for profile in pool:
            if not available(profile):
                continue
            for point, tile in sorted(tiles.items()):
                if point in occupied or tile['buildable'] not in (profile['position_type'], 'ALL'):
                    continue
                for facing in ('Right', 'Down', 'Left', 'Up'):
                    yield profile, point, facing

    def best(pool, score, priority=lambda p, cell, direction: 0):
        ranked = [(score(p, cell, direction), p, cell, direction)
                  for p, cell, direction in candidates(pool)]
        ranked = sorted((r for r in ranked if r[0] > 0), key=lambda r: (
            priority(r[1], r[2], r[3]), r[0],
            -r[1]['cost'], r[1]['oper']['name'], -r[2][1], -r[2][0], r[3]), reverse=True)
        # Equivalent facings should not spend the entire alternative budget, and
        # distinct operators should appear before repeating the same operator at
        # secondary tiles when backtracking within a narrow branch width.
        deduped, seen = [], set()
        for value, p, cell, direction in ranked:
            key = (p['oper']['name'], p['oper']['skill'], cell,
                   frozenset(footprint(p, cell, direction)),
                   frozenset(footprint(p, cell, direction, skill=True)))
            if key not in seen:
                seen.add(key)
                deduped.append((value, p, cell, direction))
        unique, used_names, overflow = [], set(), []
        for item in deduped:
            name = item[1]['oper']['name']
            if name not in used_names:
                used_names.add(name)
                unique.append(item)
                if len(unique) >= decisions.branch_width:
                    break
            else:
                overflow.append(item)
        if len(unique) < decisions.branch_width:
            unique.extend(overflow[:decisions.branch_width - len(unique)])
        _require(bool(unique), 'Required role has no useful legal coverage')
        _, profile, cell, direction = decisions.pick(unique)
        return profile, cell, direction

    rate_cache = {}

    def damage_rate(profile, eid, *, cell=None):
        row = _profile_row(profile, tiles, cell)
        key = (id(row), eid)
        cached = rate_cache.get(key)
        if cached is None:
            cached = _damage_rate(profile, eid, horizon, row=row)
            rate_cache[key] = cached
        return cached

    # Cover all blockable final approaches, rather than placing one defender per
    # spawn/route ID. A single choke can service many routes to the same goal.
    needed = {s['route_index'] for s in spawns if mechanics[s['enemy_id']].get('block_cost', 1) > 0}
    blockers = [p for p in profiles if p['position_type'] == 'MELEE'
                and p['row']['block_count_normal'] >= 1
                and p['row']['block_count_skill'] >= 2
                and p['row']['behavior'].get('ground_block', True)
                and p['row']['behavior']['mode'] != 'cost']
    dp_pool = [p for p in profiles if _is_dp_profile(p)]
    min_dp_cost = min((p['cost'] for p in dp_pool), default=0)
    weights = {r: sum(s['count'] for s in spawns if s['route_index'] == r) for r in paths}
    _require(type(capacity) is int and capacity >= 3, 'Generator needs at least three deployment slots')
    while needed:
        def block_affordability(p, cell, direction):
            intercepted = {r for r in needed if cell in paths[r]['terminal'][-3:]}
            if not intercepted:
                return 0
            etas = [eta for s in spawns if s['route_index'] in intercepted
                    and mechanics[s['enemy_id']].get('block_cost', 1) > 0
                    and not (mechanics[s['enemy_id']].get('initial_hp_ratio') is not None
                             and mechanics[s['enemy_id']].get('revive_ratio') == 0)
                    for eta in (opening_spawn_eta(problem, s),) if eta is not None]
            if not etas or problem.initial_cost is None:
                return 2
            budget = passive_dp_budget(problem, min(etas))
            if p['cost'] + min_dp_cost <= budget:
                return 2
            return 1 if p['cost'] <= budget else 0

        def block_score(p, cell, direction):
            intercepted = {r for r in needed if cell in paths[r]['terminal'][-3:]}
            if not intercepted:
                return 0
            if (not p['row']['behavior'].get('healable', True)
                    and blocker_healing_need(p, cell, paths, spawns)['required']):
                return 0
            row = _profile_row(p, tiles, cell)
            survival = (row['attributes']['maxHp'][0] / 2000 + row['attributes']['def'][0] / 500
                        + row['self_heal_per_second_skill'] / 150)
            normal = footprint(p, cell, direction)
            cover = footprint(p, cell, direction, skill=True)
            damage = sum(damage_rate(p, s['enemy_id'], cell=cell) * (
                         min(3, len(normal & paths[s['route_index']]['cells']))
                         + .35 * min(3, len(cover & paths[s['route_index']]['cells'])))
                         for s in spawns if s['route_index'] in intercepted)
            return sum(weights[r] for r in intercepted) * (10 + survival) + damage / 500 - p['cost'] / 10
        profile, cell, direction = best(blockers, block_score, priority=block_affordability)
        choose(profile, cell, direction, 'blocker')
        needed -= {r for r in needed if cell in paths[r]['terminal'][-3:]}
        _require(len(selected) <= capacity - 2, 'Too many independent approaches for the supported formation')

    # The opening DP unit can retire after paying for the main formation. Its
    # deployment slot must not permanently displace a required damage unit.
    remaining = capacity - len(selected)
    healing_slots = 2 if remaining >= 4 else 1
    healer_pool = [p for p in profiles if p['position_type'] == 'RANGED'
                   and (_is_normal_healer(p['row']['behavior'])
                        or (healing_slots >= 2 and _is_ramp_permanent_healer(p['row']['behavior'])))]
    ranged = [p for p in profiles if p['position_type'] == 'RANGED'
              and p['row']['behavior']['damage_type'] not in ('healing',)
              and p['row']['behavior'].get('damage_type_normal') != 'healing'
              and not _is_dp_profile(p)]
    # Melee units that cannot block ground enemies, or only block one enemy,
    # still deal damage from melee tiles without taking the main blocker role.
    melee_damage = [p for p in profiles if p['position_type'] == 'MELEE'
                    and (not p['row']['behavior'].get('ground_block', True)
                         or p['row']['block_count_skill'] < 2)
                    and p['row']['behavior']['damage_type'] not in ('healing',)
                    and p['row']['behavior'].get('damage_type_normal') != 'healing'
                    and not _is_dp_profile(p)]
    damage_pool = ranged + melee_damage
    fire_targets = required_normal_fire_targets(problem, [
        (x['profile'], x['point']) for x in selected if x['role'] == 'blocker'])
    fire_routes = set(fire_targets)
    damage_slots = min(3, remaining - healing_slots,
                       len({p['oper']['name'] for p in damage_pool if available(p)}))
    _require(damage_slots >= 1, 'No deployment slot remains for normal damage')

    def fire_score(p, cell, direction, *, marginal=True):
        normal = footprint(p, cell, direction)
        active = footprint(p, cell, direction, skill=True)
        result = 0
        for spawn in spawns:
            route = paths[spawn['route_index']]
            terminal = set(route['terminal'][-4:])
            existing = sum(bool(_can_hit_route(x['profile'], route, normal_only=True)
                                and footprint(x['profile'], x['point'], x['facing']) & terminal)
                           for x in selected if x['role'] == 'damage') if marginal else 0
            # Skill downtime cannot replace basic coverage at the blue gate.
            contact = ((len(normal & terminal) if _can_hit_route(p, route, normal_only=True) else 0)
                       + .35 * (len(active & terminal) if _can_hit_route(p, route, normal_only=False) else 0))
            result += spawn['count'] * damage_rate(p, spawn['enemy_id'], cell=cell) * contact / (1 + existing)
        return result

    # Select a small healing network before committing ranged placements. The
    # old independent greedy choices could scatter DPS across an unhealable map.
    # Search all one/two-medic networks and score their available damage cells.
    damage_cells, fire_cells = {}, {}
    matrix_targets = {r: {s['enemy_id'] for s in spawns if s['route_index'] == r
                         and mechanics[s['enemy_id']].get('kind') == 'matrix'} for r in fire_routes}
    for p, cell, direction in candidates(damage_pool):
        damage_cells[cell] = max(damage_cells.get(cell, 0), fire_score(p, cell, direction, marginal=False))
        cover = footprint(p, cell, direction)
        for r in fire_routes:
            if not _can_hit_route(p, paths[r], normal_only=True):
                continue
            if not cover & fire_targets[r]:
                continue
            potential = min((min(1, matrix_contact_damage(problem, p, cell, direction, r, eid)
                                / problem.enemy_attributes[eid]['maxHp'])
                             for eid in matrix_targets[r]), default=1)
            by_route = fire_cells.setdefault(cell, {})
            by_name = by_route.setdefault(r, {})
            name = p['oper']['name']
            by_name[name] = max(by_name.get(name, 0), potential)
    # Deduplicate identical (operator, tile, normal-range footprint, healer-kind)
    # placements, keeping the highest healing throughput to avoid symmetric/skill
    # blowup when searching multi-medic networks.
    best_heal_by_key = {}
    for p, cell, direction in candidates(healer_pool):
        fp = footprint(p, cell, direction)
        is_norm = _is_normal_healer(p['row']['behavior'])
        row = _profile_row(p, tiles, cell)
        hval = row['healing_per_second_skill_per_target'] * row['healing_target_limit_skill']
        hkey = (p['oper']['name'], cell, frozenset(fp), is_norm)
        prev = best_heal_by_key.get(hkey)
        if prev is None or hval > prev[5]:
            best_heal_by_key[hkey] = (p, cell, direction, fp, is_norm, hval, p['oper']['name'])
    heal_candidates = list(best_heal_by_key.values())
    healing_requirements = [{**blocker_healing_need(x['profile'], x['point'], paths, spawns),
                             'name': x['profile']['oper']['name'], 'location': list(x['point'])}
                            for x in selected if x['role'] == 'blocker']
    must_heal = {tuple(x['location']) for x in healing_requirements if x['required']}
    sorted_damage_cells = sorted(((v, cell) for cell, v in damage_cells.items()), reverse=True)
    fire_cell_set = set(fire_cells)
    networks = itertools.combinations(heal_candidates, healing_slots)
    ranked_networks = []
    for network in networks:
        if healing_slots == 2:
            h0, h1 = network
            if h0[6] == h1[6] or h0[1] == h1[1]:
                continue
            if not (h0[4] or h1[4]):
                continue
            if must_heal:
                if h0[4] and h1[4]:
                    if not must_heal <= (h0[3] | h1[3]):
                        continue
                elif h0[4]:
                    if not must_heal <= h0[3]:
                        continue
                elif not must_heal <= h1[3]:
                    continue
            cells = {h0[1], h1[1]}
            coverage = h0[3] | h1[3]
            heal_sum = h0[5] + h1[5]
        else:
            h0 = network[0]
            if not h0[4] or not must_heal <= h0[3]:
                continue
            cells = {h0[1]}
            coverage = h0[3]
            heal_sum = h0[5]
        useful_sum, useful_cnt = 0.0, 0
        for v, cell in sorted_damage_cells:
            if cell in coverage and cell not in cells:
                useful_sum += v
                useful_cnt += 1
                if useful_cnt == damage_slots:
                    break
        if useful_cnt < damage_slots:
            continue
        value = useful_sum + heal_sum
        # Do not choose a medic network that strands the only adequate normal
        # fire outside healing. This remains an optimistic placement bound;
        # distinct operators and the final damage gate are checked afterwards.
        if fire_routes:
            active_fire = (coverage & fire_cell_set) - cells
            potentials = {}
            for r in fire_routes:
                by_name = {}
                for cell in active_fire:
                    routes_at = fire_cells[cell].get(r)
                    if routes_at:
                        for name, potential in routes_at.items():
                            prev_p = by_name.get(name, 0)
                            if potential > prev_p:
                                by_name[name] = potential
                # Distinct damage operators can contribute together. Reusing one
                # exceptional profile at many tiles must not dominate this bound.
                potentials[r] = sum(sorted(by_name.values(), reverse=True)[:damage_slots])
            network_score = (min(potentials.values(), default=1),
                             sum(weights[r] * v for r, v in potentials.items()), value)
        else:
            network_score = (1, 0, value)
        if len(ranked_networks) < decisions.branch_width or network_score > ranked_networks[-1][0]:
            ranked_networks.append((network_score, network))
            ranked_networks.sort(key=lambda item: item[0], reverse=True)
            del ranked_networks[decisions.branch_width:]
    _require(bool(ranked_networks), 'No normal healing coverage network for blockers and ranged damage')
    # Stable ordering preserves the baseline's first maximum on score ties.
    ranked_networks.sort(key=lambda item: item[0], reverse=True)
    _, best_network = decisions.pick(ranked_networks)
    for item in best_network:
        choose(item[0], item[1], item[2], 'healer')
    healing = set().union(*(footprint(x['profile'], x['point'], x['facing'])
                           for x in selected if x['role'] == 'healer'))

    # Complete required normal fire before maximizing marginal damage scores.
    for _ in range(damage_slots):
        deficits = normal_fire_deficits(problem, [
            (x['profile'], x['point'], x['facing']) for x in selected if x['role'] == 'damage'],
            fire_routes, targets=fire_targets)
        def fire_priority(p, cell, direction):
            value = 0
            for r, need in deficits.items():
                missing = need['matrix_damage_missing']
                if missing:
                    value += weights[r] * min(min(1, matrix_contact_damage(
                        problem, p, cell, direction, r, eid) / amount) for eid, amount in missing.items())
                elif (need['coverage_missing'] and _can_hit_route(p, paths[r], normal_only=True)
                      and footprint(p, cell, direction) & fire_targets[r]):
                    value += weights[r]
            return value
        profile, cell, direction = best(damage_pool, lambda p, cell, direction:
            fire_score(p, cell, direction) if cell in healing else 0,
            priority=fire_priority)
        choose(profile, cell, direction, 'damage')
    if dp_pool and len(selected) <= capacity:
        # A pure DP unit has no facing-sensitive tactical score; prefer inward
        # placement. Combat DP units also reward covering active routes.
        xmax, ymax = max(x for x, y in tiles), max(y for x, y in tiles)
        def inward_margin(cell, direction):
            return {'Right': xmax-cell[0], 'Left': cell[0],
                    'Down': ymax-cell[1], 'Up': cell[1]}[direction]
        def dp_score(p, cell, direction):
            base_val = (1000 - sum(weights[r] for r in paths if cell in paths[r]['terminal'])
                        - p['cost'] + .001 * inward_margin(cell, direction))
            if p['row']['behavior']['mode'] != 'cost':
                base_val += min(50., fire_score(p, cell, direction, marginal=False) / 500.)
            return base_val
        profile, cell, direction = best(dp_pool, dp_score)
        choose(profile, cell, direction, 'dp')

    # A blocker or an expanded skill range cannot satisfy independent fire.
    missing = []
    for r in sorted(fire_routes):
        route = paths[r]
        if not any(_footprint(x['profile'], x['point'], x['facing']) & fire_targets[r]
                   for x in selected if x['role'] == 'damage'
                   and _can_hit_route(x['profile'], route, normal_only=True)):
            missing.append(r)
    _require(not missing, 'Exposed final approaches lack independent normal DPS: ' + str(missing))
    _require(not normal_fire_deficits(problem, [
        (x['profile'], x['point'], x['facing']) for x in selected if x['role'] == 'damage'],
        fire_routes, targets=fire_targets),
        'Exposed matrix streams lack finite-contact normal damage')

    indices = {id(p): i for i, p in enumerate(profiles)}
    return Formation(tuple(Placement(indices[id(x['profile'])], x['point'], x['facing'], x['role'])
                           for x in selected), retire_dp=len(selected) > capacity)
