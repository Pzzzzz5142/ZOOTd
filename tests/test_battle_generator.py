"""Synthetic tactical search tests; no Box, network, device or private plans."""
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from maa_planner.battle_generator import (active_spawns, blocker_healing_need, deployment_order,
                                         generate_plan, terminal_paths)
from maa_planner.battle_solver import BattleSolverError
from maa_planner.copilot_matcher import OperatorCatalog, OperatorIdentity
from maa_planner.operator_box import Operator, OperatorBox, SkillProgress
from maa_planner.util import canonical_json, sha256_bytes


def problem():
    tiles = [{'x': x, 'y': y, 'buildable': 'MELEE' if y == 1 else 'RANGED',
              'tile_key': 'tile_road' if y == 1 else 'tile_wall',
              'passable_mask': 'ALL' if y == 1 else 'FLY_ONLY'}
             for y in range(3) for x in range(6)]
    return {'schema': 1, 'stage': {'stage_id': 'synthetic', 'code': 'T-EX-1',
             'battle_id': 'synthetic', 'difficulty': 'NORMAL'},
            'map': {'rows': 3, 'cols': 6, 'coordinate_system': 'top-left', 'tiles': tiles},
            'routes': [{'index': 0, 'motion_mode': 'WALK', 'start': [0, 1],
                        'end': [5, 1], 'checkpoints': []}],
            'enemies': {'enemy': {'id': 'enemy', 'name': 'Synthetic enemy',
                         'attributes': {'maxHp': 1000, 'def': 0, 'magicResistance': 0}}},
            'spawns': [{'route_index': 0, 'count': 5, 'enemy_id': 'enemy', 'raw': {}}],
            'options': {'characterLimit': 3}, 'mechanics': {'unknown': [], 'predefines': {}}}


def profile(name, role, offsets, *, ground_block=True):
    healing = role == 'healer'
    return {'oper': {'name': name, 'skill': 1, 'skill_usage': 1},
            'cost': 10, 'position_type': 'MELEE' if role == 'blocker' else 'RANGED',
            'normal_offsets': offsets, 'skill_offsets': offsets,
            'row': {'behavior': {'damage_type': 'healing' if healing else 'physical',
                                 'mode': 'duration', 'ground_block': ground_block},
                    'attributes': {'maxHp': [2000, 2000], 'def': [400, 400]},
                    'block_count_normal': 2 if role == 'blocker' else 0,
                    'block_count_skill': 2 if role == 'blocker' else 0,
                    'self_heal_per_second_skill': 0, 'attack_interval_normal': 1,
                    'healing_per_second_skill_per_target': 200, 'healing_target_limit_skill': 2,
                    'matchups': [] if healing else [{'enemy_id': 'enemy',
                        'duel': {'damage': 1000, 'kill_time': 5}, 'rotation': {'average_dps': 200}}]}}


class GeneratorTests(unittest.TestCase):
    def setUp(self):
        self.graph = problem()
        names = ('Guard', 'Caster', 'Medic', 'Special')
        self.catalog = OperatorCatalog([OperatorIdentity(n, n, {1: n + '_s1'}) for n in names])
        self.box = OperatorBox('fixture', '2026-10-18', 'private-fixture', {
            n: Operator(n, 2, 70, 1, 7, {n + '_s1': SkillProgress(0)}, {})
            for n in names})
        self.chars = {n: {'name': n, 'position': 'MELEE' if n in ('Guard', 'Special') else 'RANGED'}
                      for n in names}
        self.profiles = [profile('Guard', 'blocker', [[0, 0], [1, 0]]),
                         profile('Caster', 'damage', [[0, 0], [1, -1], [1, 0], [1, 1], [2, 0]]),
                         profile('Medic', 'healer', [[x, y] for x in range(3) for y in range(-1, 2)])]

    def generate(self, **changes):
        research = {'schema': 1, 'graph_sha256': sha256_bytes(canonical_json(self.graph)),
                    'mechanics': {}, 'sources': ['synthetic fixture']}
        with patch('maa_planner.battle_generator._profiles', return_value=(self.profiles, [])), \
                patch('maa_planner.battle_generator.evaluate_plan', return_value={'proof_status': 'unproven'}):
            return generate_plan(self.graph, self.box, self.catalog, self.chars, {}, {},
                                 research=changes.pop('research', research), **changes)

    def test_generates_deterministic_legal_distinct_roles_and_never_proves_clear(self):
        a, b = self.generate(), self.generate()
        self.assertEqual(a, b)
        self.assertEqual(a['generation']['proof_status'], 'unproven')
        self.assertEqual({r['role'] for r in a['generation']['choices']}, {'blocker', 'damage', 'healer'})
        self.assertEqual(len({tuple(r['location']) for r in a['generation']['choices']}), 3)
        self.assertNotIn('private-fixture', str(a))
        self.assertFalse(any('elapsed_time' in a for a in a['copilot']['actions']))

    def test_healer_must_cover_others_with_normal_range(self):
        self.profiles[-1]['normal_offsets'] = [[0, 0]]
        with self.assertRaisesRegex(BattleSolverError, 'coverage'):
            self.generate()

    def test_new_enemy_mechanic_or_changed_research_stops_generation(self):
        with self.assertRaisesRegex(BattleSolverError, 'exact graph'):
            self.generate(research={'schema': 1, 'graph_sha256': 'old'})
        self.graph['enemies']['enemy']['skills'] = [{'new_skill': True}]
        with self.assertRaisesRegex(BattleSolverError, 'enemy adapters'):
            self.generate()

    def test_normal_hidden_groups_follow_exact_difficulty_not_all_spawns(self):
        self.graph['mechanics']['runes'] = [
            {'key': 'level_hidden_group_enable', 'difficultyMask': 'FOUR_STAR',
             'blackboard': [{'key': 'key', 'valueStr': 'raid'}]},
            {'key': 'level_hidden_group_enable', 'difficultyMask': 'NORMAL',
             'blackboard': [{'key': 'key', 'valueStr': 'normal'}]}]
        self.graph['spawns'] = [dict(self.graph['spawns'][0], raw={'hiddenGroup': g})
                                for g in (None, 'normal', 'raid')]
        self.assertEqual([s['raw']['hiddenGroup'] for s in active_spawns(self.graph)], [None, 'normal'])

    def test_unknown_rune_random_group_and_forbidden_tiles_are_not_acknowledged_away(self):
        for key, value in [('runes', [{'key': 'enemy_attribute_mul', 'difficultyMask': 'NORMAL'}]),
                           ('tilesDisallowToLocate', [[1, 1]]), ('branches', ['unknown'])]:
            with self.subTest(key=key):
                g = copy.deepcopy(self.graph)
                self.graph['mechanics'][key] = value
                with self.assertRaises(BattleSolverError):
                    self.generate()
                self.graph = g
        self.graph['spawns'][0]['raw']['randomType'] = 'UNKNOWN_FUTURE_RANDOM'
        with self.assertRaisesRegex(BattleSolverError, 'Random spawn'):
            active_spawns(self.graph)

    def test_teleport_gap_is_never_walked_for_coverage(self):
        route = self.graph['routes'][0]
        route.update(start=[0, 1], checkpoints=[{'type': 'DISAPPEAR'},
                     {'type': 'APPEAR_AT_POS', 'position': [3, 1]}])
        path = terminal_paths(self.graph, self.graph['spawns'])[0]
        self.assertNotIn((2, 1), path['cells'])
        self.assertEqual(path['terminal'], [(3, 1), (4, 1)])

    def test_regeneration_shortfall_requires_healing_only_on_intercepted_enemy_routes(self):
        guard = self.profiles[0]
        guard['row']['self_heal_per_second_skill'] = 192
        guard['row']['matchups'][0]['max_stacks_incoming_physical_dps'] = 430
        paths = terminal_paths(self.graph, self.graph['spawns'])
        need = blocker_healing_need(guard, (3, 1), paths, self.graph['spawns'])
        self.assertTrue(need['required'])
        self.assertEqual(need['modeled_peak_physical_dps'], 430)
        # An enemy on a different lane must not mandate healing this blocker.
        self.assertFalse(blocker_healing_need(guard, (3, 0), paths, self.graph['spawns'])['required'])
        guard['row']['self_heal_per_second_skill'] = 500
        self.assertFalse(blocker_healing_need(guard, (3, 1), paths, self.graph['spawns'])['required'])

    def test_melee_damage_without_ground_block_is_not_a_blocker(self):
        self.graph['options']['characterLimit'] = 4
        special = profile('Special', 'damage', [[0, 0], [1, 0], [2, 0], [1, -1], [1, 1]],
                          ground_block=False)
        special['position_type'] = 'MELEE'
        special['row']['block_count_normal'] = 2
        special['row']['block_count_skill'] = 2
        special['row']['matchups'][0]['duel'] = {'damage': 100000, 'kill_time': 1}
        special['row']['matchups'][0]['rotation']['average_dps'] = 100000
        self.profiles.append(special)
        result = self.generate()
        choices = {row['name']: row['role'] for row in result['generation']['choices']}
        self.assertEqual(choices.get('Special'), 'damage')
        self.assertNotEqual(choices.get('Special'), 'blocker')

    def test_dp_facing_prefers_inward_room_when_tactical_scores_tie(self):
        self.graph['options']['characterLimit'] = 4
        dp = profile('Special', 'blocker', [[0, 0], [1, 0]])
        dp['row']['behavior']['mode'] = 'cost'
        self.profiles.append(dp)
        result = self.generate()
        choice = next(c for c in result['generation']['choices'] if c['role'] == 'dp')
        self.assertEqual(choice['location'], [5, 1])
        self.assertEqual(choice['direction'], 'Left')

    def test_opening_dp_retires_before_the_final_unit_reaches_the_map_limit(self):
        dp = profile('Special', 'blocker', [[0, 0], [1, 0]])
        dp['row']['behavior']['mode'] = 'cost'
        self.profiles.append(dp)
        result = self.generate()
        self.assertTrue(result['generation']['opening_dp_retired'])
        active, peak = set(), 0
        for action in result['copilot']['actions']:
            if action['type'] == 'Deploy':
                active.add(action['name'])
            elif action['type'] == 'Retreat':
                self.assertEqual(action['name'], 'Special')
                active.remove(action['name'])
            peak = max(peak, len(active))
        self.assertEqual(peak, 3)
        self.assertEqual(active, {'Guard', 'Caster', 'Medic'})

    def test_early_unblockable_pressure_precedes_later_expensive_frontline(self):
        self.profiles[1]['cost'] = 20
        selected = [{'profile': self.profiles[0], 'point': (3, 1), 'facing': 'Right', 'role': 'blocker'},
                    {'profile': self.profiles[1], 'point': (3, 0), 'facing': 'Down', 'role': 'damage'},
                    {'profile': self.profiles[2], 'point': (2, 0), 'facing': 'Down', 'role': 'healer'}]
        p = SimpleNamespace(paths=terminal_paths(self.graph, self.graph['spawns']),
            mechanics={'inactive': {'initial_hp_ratio': .6, 'revive_ratio': 0},
                       'fast': {'block_cost': 0}, 'enemy': {'block_cost': 1}},
            spawns=[{'enemy_id': eid, 'route_index': 0, 'wave': 0, 'fragment': f, 'pre_delay': delay}
                    for eid, f, delay in [('inactive', 0, 0), ('fast', 1, 100), ('enemy', 2, 0)]])
        order = deployment_order(p, selected)
        self.assertEqual([x['role'] for x in order], ['damage', 'healer', 'blocker'])
        # Fragment-local delays are never summed into absolute times. Earlier
        # blockable pressure reverses the choice even though DPS still covers it.
        p.spawns[-1].update(fragment=0, pre_delay=5)
        self.assertEqual(deployment_order(p, selected)[0]['role'], 'blocker')

    def test_blocker_precedes_cheaper_dps_when_tied_on_first_blockable_pressure(self):
        self.profiles[0]['cost'] = 24
        self.profiles[1]['cost'] = 21
        selected = [{'profile': self.profiles[0], 'point': (3, 1), 'facing': 'Right', 'role': 'blocker'},
                    {'profile': self.profiles[1], 'point': (3, 0), 'facing': 'Down', 'role': 'damage'},
                    {'profile': self.profiles[2], 'point': (2, 0), 'facing': 'Down', 'role': 'healer'}]
        p = SimpleNamespace(paths=terminal_paths(self.graph, self.graph['spawns']),
                            mechanics={'enemy': {'block_cost': 1}},
                            spawns=[{'enemy_id': 'enemy', 'route_index': 0,
                                     'wave': 0, 'fragment': 0, 'pre_delay': 3.0}])
        order = deployment_order(p, selected)
        self.assertEqual([x['role'] for x in order], ['blocker', 'damage', 'healer'])

    def test_opening_dp_affordability_prefers_affordable_blocker_over_expensive_one(self):
        self.graph['options'].update(initialCost=10, costIncreaseTime=1.0, moveMultiplier=0.5)
        self.graph['enemies']['enemy']['attributes']['moveSpeed'] = 3.0
        self.graph['spawns'][0].update(wave=0, fragment=0, pre_delay=3.0)
        # Expensive blocker (cost 23) has higher damage than cheap blocker (cost 10),
        # but passive budget before arrival (~5.7s -> ~13.7 DP) cannot afford cost 23.
        self.profiles[0]['cost'] = 23
        self.profiles[0]['row']['matchups'][0]['duel'] = {'damage': 100000, 'kill_time': 1}
        self.profiles[0]['row']['matchups'][0]['rotation']['average_dps'] = 100000
        cheap = profile('Special', 'blocker', [[0, 0], [1, 0]])
        cheap['cost'] = 10
        self.profiles.append(cheap)
        result = self.generate()
        blocker = next(c for c in result['generation']['choices'] if c['role'] == 'blocker')
        self.assertEqual(blocker['name'], 'Special')

    def test_second_lane_blocker_precedes_redundant_dps_units(self):
        second = profile('Guard2', 'blocker', [[0, 0], [1, 0]])
        second['cost'] = 23
        dps2 = profile('Caster2', 'damage', [[0, 0], [1, 0], [2, 0]])
        dps2['cost'] = 20
        selected = [
            {'profile': self.profiles[0], 'point': (3, 1), 'facing': 'Right', 'role': 'blocker'},
            {'profile': second, 'point': (4, 1), 'facing': 'Right', 'role': 'blocker'},
            {'profile': self.profiles[1], 'point': (3, 0), 'facing': 'Down', 'role': 'damage'},
            {'profile': dps2, 'point': (2, 0), 'facing': 'Down', 'role': 'damage'},
            {'profile': self.profiles[2], 'point': (1, 0), 'facing': 'Right', 'role': 'healer'},
        ]
        paths = {0: {'terminal': [(0, 1), (1, 1), (2, 1), (3, 1)], 'motion': 'WALK'},
                 1: {'terminal': [(0, 2), (1, 2), (4, 1)], 'motion': 'WALK'}}
        p = SimpleNamespace(paths=paths, mechanics={'enemy': {'block_cost': 1}},
                            spawns=[{'enemy_id': 'enemy', 'route_index': 0, 'wave': 0, 'fragment': 0, 'pre_delay': 3.0},
                                    {'enemy_id': 'enemy', 'route_index': 1, 'wave': 0, 'fragment': 0, 'pre_delay': 25.0}])
        order = deployment_order(p, selected)
        self.assertEqual([x['role'] for x in order[:2]], ['blocker', 'blocker'])

    def test_active_stream_and_unblockable_flyer_precede_long_waiting_lane(self):
        parked_blocker = profile('ParkedGuard', 'blocker', [[0, 0]])
        parked_blocker['cost'] = 10
        parked_dps = profile('ParkedCaster', 'damage', [[0, 0], [0, -1]])
        parked_dps['cost'] = 20
        parked_dps['row']['behavior'].update(air_target_normal=True, air_target_skill=True)
        aa_dps = profile('AntiAir', 'damage', [[0, 0], [0, -1]])
        aa_dps['cost'] = 21
        aa_dps['row']['behavior'].update(air_target_normal=True, air_target_skill=True)
        selected = [
            {'profile': parked_blocker, 'point': (5, 1), 'facing': 'Right', 'role': 'blocker'},
            {'profile': self.profiles[0], 'point': (1, 4), 'facing': 'Down', 'role': 'blocker'},
            {'profile': parked_dps, 'point': (5, 2), 'facing': 'Right', 'role': 'damage'},
            {'profile': aa_dps, 'point': (1, 4), 'facing': 'Right', 'role': 'damage'},
            {'profile': self.profiles[2], 'point': (2, 2), 'facing': 'Right', 'role': 'healer'},
        ]
        paths = {
            0: {'terminal': [(4, 1), (5, 1), (6, 1)], 'motion': 'WALK'},
            1: {'terminal': [(1, 6), (1, 5), (1, 4)], 'motion': 'WALK'},
            2: {'terminal': [(3, 3), (2, 3), (1, 3)], 'motion': 'FLY'},
        }
        p = SimpleNamespace(
            paths=paths,
            mechanics={'turret': {'block_cost': 1}, 'dog': {'block_cost': 1}, 'flyer': {'block_cost': 0}},
            route_waits={0: 100.0, 1: 0.0, 2: 0.0},
            fragment_starts={(0, 0): 0.0, (0, 1): 6.0, (0, 2): 16.0},
            spawns=[
                {'enemy_id': 'turret', 'route_index': 0, 'wave': 0, 'fragment': 0, 'pre_delay': 0.0},
                {'enemy_id': 'dog', 'route_index': 1, 'wave': 0, 'fragment': 1, 'pre_delay': 2.0},
                {'enemy_id': 'flyer', 'route_index': 2, 'wave': 0, 'fragment': 2, 'pre_delay': 2.0},
            ],
        )
        order = deployment_order(p, selected)
        self.assertEqual([x['profile']['oper']['name'] for x in order],
                         ['Guard', 'AntiAir', 'Medic', 'ParkedGuard', 'ParkedCaster'])

    def test_search_prefers_modeled_dream_tile_when_sp_recovery_increases_dps(self):
        # Give two equivalent ranged tiles (2, 0) and (3, 0) where only (3, 0)
        # is a dream wall whose tile-specific evaluation yields higher DPS.
        for tile in self.graph['map']['tiles']:
            if (tile['x'], tile['y']) == (3, 0):
                tile['tile_key'] = 'tile_act56side_dream_wall'
        dream_row = copy.deepcopy(self.profiles[1]['row'])
        dream_row['matchups'][0]['rotation']['average_dps'] *= 2
        self.profiles[1]['tile_rows'] = {'tile_act56side_dream_wall': dream_row}
        self.profiles[1]['normal_offsets'] = [[0, 0], [0, 1]]
        self.profiles[1]['skill_offsets'] = [[0, 0], [0, 1]]
        self.profiles[2]['normal_offsets'] = [[x, y] for x in range(-5, 6) for y in range(-3, 4)]
        self.profiles[2]['skill_offsets'] = self.profiles[2]['normal_offsets']
        result = self.generate(strategy='greedy')
        caster = next(c for c in result['generation']['choices'] if c['role'] == 'damage')
        self.assertEqual(caster['location'], [3, 0])

    def test_fly_route_requires_anti_air_normal_fire_and_rejects_ground_only_dps(self):
        self.graph['enemies']['flyer'] = {
            'id': 'flyer', 'name': 'Flyer', 'motion': 'FLY',
            'attributes': {'maxHp': 3000, 'atk': 200, 'def': 100, 'magicResistance': 0,
                           'moveSpeed': 1.0, 'baseAttackTime': 2.0, 'attackSpeed': 100.0},
            'skills': None, 'talent_blackboard': None}
        self.graph['routes'].append({
            'index': 1, 'motion_mode': 'FLY', 'start': [0, 0], 'end': [5, 1],
            'checkpoints': [{'type': 'MOVE', 'position': [2, 0]}]})
        self.graph['spawns'].append({'enemy_id': 'flyer', 'route_index': 1, 'count': 2,
                                     'wave': 0, 'fragment': 0, 'pre_delay': 10.0, 'interval': 2.0, 'raw': {}})
        # Ground-only ranged DPS cannot satisfy the flying route.
        self.profiles[1]['row']['behavior'].update(air_target_normal=False, air_target_skill=False)
        with self.assertRaisesRegex(BattleSolverError, 'healing|normal'):
            self.generate()
        # Adding verified anti-air normal DPS satisfies the flying route.
        self.profiles[1]['row']['behavior'].update(air_target_normal=True, air_target_skill=True)
        self.profiles[1]['row']['matchups'].append({'enemy_id': 'flyer', 'duel': {'damage': 3000, 'kill_time': 2},
                                                    'rotation': {'average_dps': 800, 'effects': {}}})
        result = self.generate()
        self.assertIn(1, result['generation']['metrics']['required_normal_fire_routes'])

    def test_skill_only_healer_cannot_satisfy_normal_healing_coverage(self):
        self.profiles[2]['row']['behavior']['damage_type_normal'] = 'arts'
        with self.assertRaisesRegex(BattleSolverError, 'healing'):
            self.generate()

    def test_reviewed_dctwch_boss_branch_is_admitted_while_unknown_branch_fails_closed(self):
        self.graph['mechanics']['runes'] = [{
            'difficultyMask': 'ALL', 'key': 'env_system_new',
            'blackboard': [
                {'key': 'key', 'value': 0.0, 'valueStr': 'env_056_act56side_dreamkeeper_manager_iter2'},
                {'key': 'disable_sp_burst', 'value': 1.0, 'valueStr': None},
                {'key': 'sp_depletion_per_sec', 'value': -0.5, 'valueStr': None},
            ]}]
        self.graph['enemies']['enemy_1599_dctwch'] = {
            'id': 'enemy_1599_dctwch', 'name': 'Witch', 'motion': 'FLY',
            'attributes': {'maxHp': 56000, 'atk': 550, 'def': 500, 'magicResistance': 50,
                           'moveSpeed': 1.0, 'baseAttackTime': 3.0, 'attackSpeed': 100.0},
            'skills': None,
            'talent_blackboard': [
                {'key': 'Reborn.duration', 'value': 1.0, 'valueStr': None},
                {'key': 'Reborn.disappear_duration', 'value': 3.0, 'valueStr': None},
                {'key': 'Reborn.branch_id', 'value': 0.0, 'valueStr': 'dctwch_p2_route'},
            ]}
        self.graph['routes'].append({'index': 1, 'motion_mode': 'FLY', 'start': [0, 0], 'end': [5, 1],
                                     'checkpoints': []})
        self.graph['spawns'].append({'enemy_id': 'enemy_1599_dctwch', 'route_index': 1, 'count': 1,
                                     'wave': 0, 'fragment': 0, 'pre_delay': 20.0, 'interval': 1.0, 'raw': {}})
        self.graph['mechanics']['extraRoutes'] = [{'motionMode': 'FLY'}]
        self.graph['mechanics']['branches'] = {
            'dctwch_p2_route': {'phases': [{'actions': [
                {'actionType': 'SPAWN', 'key': 'enemy_1599_dctwch', 'count': 1, 'routeIndex': 0}]}]}}
        self.profiles[1]['row']['behavior'].update(air_target_normal=True, air_target_skill=True)
        self.profiles[1]['row']['matchups'].append({'enemy_id': 'enemy_1599_dctwch',
                                                    'duel': {'damage': 56000, 'kill_time': 40},
                                                    'rotation': {'average_dps': 1200, 'effects': {}}})
        result = self.generate()
        self.assertEqual(result['generation']['proof_status'], 'unproven')

        # Mixed enemy in the boss branch or out-of-range extraRoute must fail closed.
        self.graph['mechanics']['branches']['dctwch_p2_route']['phases'][0]['actions'][0]['key'] = 'enemy_other'
        with self.assertRaisesRegex(BattleSolverError, 'Conditional wave branches'):
            self.generate()

    def test_global_skill_range_scores_all_routes_without_cheating_normal_fire(self):
        # Put a flyer on route 1 whose terminal is outside Caster's 1-tile normal range.
        self.graph['enemies']['flyer'] = {
            'id': 'flyer', 'name': 'Flyer', 'motion': 'FLY',
            'attributes': {'maxHp': 3000, 'atk': 200, 'def': 100, 'magicResistance': 0,
                           'moveSpeed': 1.0, 'baseAttackTime': 2.0, 'attackSpeed': 100.0},
            'skills': None, 'talent_blackboard': None}
        self.graph['routes'].append({'index': 1, 'motion_mode': 'FLY', 'start': [0, 0], 'end': [5, 1],
                                     'checkpoints': []})
        self.graph['spawns'].append({'enemy_id': 'flyer', 'route_index': 1, 'count': 1,
                                     'wave': 0, 'fragment': 0, 'pre_delay': 5.0, 'interval': 1.0, 'raw': {}})
        self.profiles[1]['normal_offsets'] = [[0, 0]]
        self.profiles[1]['skill_offsets'] = [[0, 0]]
        self.profiles[1]['row']['behavior'].update(
            global_skill_range=True, air_target_normal=True, air_target_skill=True)
        self.profiles[1]['row']['matchups'].append({
            'enemy_id': 'flyer', 'duel': {'damage': 3000, 'kill_time': 2},
            'rotation': {'average_dps': 800, 'effects': {}}})
        # Global skill range must NOT satisfy required normal fire at the flying blue gate.
        with self.assertRaisesRegex(BattleSolverError, 'healing|normal'):
            self.generate()
        # Removing the flying route lets global skill range score route 0 even from an off-route tile.
        self.graph['routes'].pop()
        self.graph['spawns'].pop()
        result = self.generate()
        self.assertGreater(result['generation']['metrics']['route_damage_scores']['0'], 0)

    def test_combat_dp_unit_enters_dp_pool_and_prefers_covering_active_routes(self):
        self.graph['options']['characterLimit'] = 4
        combat_dp = profile('Special', 'blocker', [[0, 0], [1, 0], [2, 0]])
        combat_dp['row']['block_count_normal'] = 1
        combat_dp['row']['block_count_skill'] = 1
        combat_dp['row']['behavior'].update(mode='duration', generates_dp=True)
        combat_dp['row']['matchups'][0]['duel'] = {'damage': 2000, 'kill_time': 4}
        combat_dp['row']['matchups'][0]['rotation']['average_dps'] = 500
        self.profiles.append(combat_dp)
        result = self.generate()
        dp_choice = next(c for c in result['generation']['choices'] if c['role'] == 'dp')
        self.assertEqual(dp_choice['name'], 'Special')
        self.assertFalse(result['generation']['opening_dp_retired'])
        # Non-retired combat DP contributes to route score, and is NOT placed in damage role.
        self.assertGreater(result['generation']['metrics']['total_route_damage_score'], 0)

    def test_ramp_permanent_healer_is_admitted_only_as_second_medic_not_sole_healer(self):
        # Sole healer with permanent_after_activations=2 and non-healing normal attack must fail.
        self.profiles[2]['row']['behavior'].update(
            damage_type='healing', damage_type_normal='arts', permanent_after_activations=2)
        with self.assertRaisesRegex(BattleSolverError, 'healing'):
            self.generate()
        # With capacity >= 5 (healing_slots=2) and one normal healer covering blockers,
        # the ramp-permanent healer is admitted as the second medic.
        self.graph['options']['characterLimit'] = 5
        self.catalog = OperatorCatalog([
            OperatorIdentity(n, n, {1: n + '_s1'})
            for n in ('Guard', 'Caster', 'Medic', 'Special', 'Medic2')])
        self.box.operators['Medic2'] = Operator('Medic2', 2, 70, 1, 7, {'Medic2_s1': SkillProgress(0)}, {})
        self.chars['Medic2'] = {'name': 'Medic2', 'position': 'RANGED'}
        normal_medic = profile('Medic2', 'healer', [[x, y] for x in range(-3, 4) for y in range(-2, 3)])
        self.profiles.append(normal_medic)
        result = self.generate()
        healers = {c['name'] for c in result['generation']['choices'] if c['role'] == 'healer'}
        self.assertEqual(healers, {'Medic', 'Medic2'})

    def test_one_block_melee_dps_and_unhealable_blocker_constraints(self):
        self.graph['options']['characterLimit'] = 4
        duelist = profile('Special', 'blocker', [[0, 0], [1, 0], [2, 0]])
        duelist['row']['block_count_normal'] = 1
        duelist['row']['block_count_skill'] = 1
        duelist['row']['matchups'][0]['duel'] = {'damage': 100000, 'kill_time': 1}
        duelist['row']['matchups'][0]['rotation']['average_dps'] = 100000
        self.profiles.append(duelist)
        result = self.generate()
        choices = {c['name']: c['role'] for c in result['generation']['choices']}
        self.assertEqual(choices.get('Special'), 'damage')

        # Unhealable blocker: self-heal suffices when pressure==0 (no medic required),
        # but shortfall fails closed even if placed inside a medic's range.
        guard = self.profiles[0]
        guard['row']['behavior']['healable'] = False
        guard['row']['self_heal_per_second_skill'] = 100.
        paths = terminal_paths(self.graph, self.graph['spawns'])
        need_ok = blocker_healing_need(guard, (3, 1), paths, self.graph['spawns'])
        self.assertFalse(need_ok['required'])
        self.assertFalse(need_ok['healable'])
        guard['row']['matchups'][0]['max_stacks_incoming_physical_dps'] = 500.
        need_bad = blocker_healing_need(guard, (3, 1), paths, self.graph['spawns'])
        self.assertTrue(need_bad['required'])
        self.assertFalse(need_bad['healable'])
        with self.assertRaisesRegex(BattleSolverError, 'coverage'):
            self.generate()


if __name__ == '__main__':
    unittest.main()
