"""Source-bound combat estimates against the actual stage enemies.

Damage packets and supported state transitions are executable models. A duel
is an explicit continuous-contact scenario, never a full-map victory proof.
Unimplemented skills, talents, equipment and environmental interactions remain
visible, rather than silently acquiring a favorable generic interpretation.
"""
from __future__ import annotations

import copy
import heapq
import math

from .battle_solver import BattleSolverError, _require, _map, _shortest, _fly_line, _rotate
from .util import canonical_json, sha256_bytes
from .combat_effects import TargetEffects

MODEL_VERSION = 11


def active_environment(graph):
    """Return the reviewed active environment rune, or fail closed on an unknown one."""
    difficulty = graph.get('stage', {}).get('difficulty', 'NORMAL')
    active = []
    for rune in graph.get('mechanics', {}).get('runes') or []:
        if rune.get('key') != 'env_system_new':
            continue
        mask = rune.get('difficultyMask')
        if mask is not None and mask not in (difficulty, 'ALL'):
            continue
        active.append(rune)
    if not active:
        return None
    _require(len(active) == 1, 'Multiple active environment runes are unsupported')
    rows = active[0].get('blackboard') or []
    keys = [r.get('valueStr') for r in rows if isinstance(r, dict) and r.get('key') == 'key']
    _require(len(keys) == 1 and isinstance(keys[0], str), 'Unmodeled active environment')
    env_id = keys[0]
    if env_id == 'env_044_act52side':
        _require(rows in ([{'key': 'key', 'value': 0.0, 'valueStr': 'env_044_act52side'}],
                          [{'key': 'key', 'valueStr': 'env_044_act52side'}]),
                 'Unmodeled active environment')
        return {'id': env_id, 'sp_recovery_add': 0.0}
    if env_id == 'env_056_act56side_dreamkeeper_manager_iter2':
        allowed = {'key', 'disable_sp_burst', 'sp_depletion_per_sec'}
        _require(all(isinstance(r, dict) and r.get('key') in allowed for r in rows),
                 'Unmodeled active environment parameter')
        bb = blackboard(rows)
        depletion = bb.get('sp_depletion_per_sec', 0.0)
        _require(depletion <= 0.0, 'Unsupported positive SP depletion')
        if 'disable_sp_burst' in bb:
            _require(bb['disable_sp_burst'] in (0.0, 1.0), 'Unsupported disable_sp_burst flag')
        return {'id': env_id, 'sp_recovery_add': depletion}
    raise BattleSolverError('Unmodeled active environment')


def number(value, label, minimum=0):
    _require(type(value) in (int, float) and math.isfinite(value) and value >= minimum,
             'Invalid combat value: ' + label)
    return float(value)


def blackboard(rows):
    result = {}
    for row in rows or []:
        _require(isinstance(row, dict) and isinstance(row.get('key'), str)
                 and row['key'] not in result, 'Invalid or duplicate combat blackboard key')
        if row.get('valueStr') is not None:
            continue
        result[row['key']] = number(row.get('value'), row['key'], -1e9)
    return result


def damage_packet(attack, damage_type, *, defense=0, resistance=0, elemental_resistance=0,
                  flat_penetration=0, percent_penetration=0, reduction=0, damage_scale=1):
    """One damage instance: penetration before mitigation; minimum before reduction."""
    a = number(attack, 'attack')
    d, r = number(defense, 'defense'), number(resistance, 'resistance')
    flat = number(flat_penetration, 'flat penetration')
    percent = number(percent_penetration, 'percent penetration')
    reduced = number(reduction, 'reduction')
    scale = number(damage_scale, 'damage scale')
    _require(percent <= 1 and reduced <= 1, 'Combat fraction outside 0..1')
    if damage_type == 'physical':
        base = max(.05 * a, a - max(0, d - flat) * (1 - percent))
    elif damage_type == 'arts':
        effective = max(0, r - flat) * (1 - percent)
        base = max(.05 * a, a * max(0, 1 - effective / 100))
    elif damage_type == 'elemental':
        base = max(.05 * a, a * max(0, 1 - number(elemental_resistance, 'elemental resistance') / 100))
    elif damage_type in ('true', 'healing'):
        base = a
    else:
        raise BattleSolverError('Unsupported damage type: ' + str(damage_type))
    return base * scale * (1 - reduced)


def attack_interval(base, speed):
    return number(base, 'attack interval', .000001) / (min(600, max(20, number(speed, 'attack speed'))) / 100)


def skill_attack_interval(base_bat, base_aspd, behavior):
    if behavior.get('interval_override') is not None:
        return number(behavior['interval_override'], 'interval override', .000001)
    return attack_interval((base_bat + behavior['interval_add']) * behavior.get('interval_scale', 1.0),
                           base_aspd + behavior['speed_add'])


def interpolate(frames, level):
    _require(isinstance(frames, list) and bool(frames), 'Missing attribute keyframes')
    frames = sorted(frames, key=lambda f: f['level'])
    _require(frames[0]['level'] <= level <= frames[-1]['level'], 'Progression outside attribute keyframes')
    low = max((f for f in frames if f['level'] <= level), key=lambda f: f['level'])
    high = min((f for f in frames if f['level'] >= level), key=lambda f: f['level'])
    ratio = (level - low['level']) / (high['level'] - low['level']) if high['level'] != low['level'] else 0
    return {k: number(v, k, -1e9) + ratio * (number(high['data'][k], k, -1e9) - v)
            for k, v in low['data'].items() if type(v) in (int, float)}


def operator_attributes(char, progress):
    _require(progress.elite is not None and progress.level is not None and progress.potential is not None,
             'Unknown combat progression')
    phases = char['phases']
    _require(0 <= progress.elite < len(phases), 'Unknown combat elite phase')
    attrs = interpolate(phases[progress.elite]['attributesKeyFrames'], progress.level)
    unknown = ['attribute_rounding:linear_estimate']
    mapping = {'ATK': 'atk', 'DEF': 'def', 'MAX_HP': 'maxHp', 'COST': 'cost',
               'ATTACK_SPEED': 'attackSpeed', 'RESPAWN_TIME': 'respawnTime'}
    for potential in char.get('potentialRanks', [])[:progress.potential - 1]:
        if potential.get('type') != 'BUFF':
            unknown.append('potential:custom_effect')
            continue
        for modifier in potential.get('buff', {}).get('attributes', {}).get('attributeModifiers', []):
            key = mapping.get(modifier.get('attributeType'))
            if key and modifier.get('formulaItem') == 'ADDITION':
                attrs[key] += number(modifier['value'], key, -1e9)
            else:
                unknown.append('potential:unknown_modifier')
    maximum = (char.get('favorKeyFrames') or [{'data': {}}])[-1]['data']
    if progress.favor_percent is None:
        unknown.append('trust:account_snapshot_has_no_trust')
        bounds = {k: [v, v + maximum.get(k, 0)] for k, v in attrs.items()}
    else:
        # Source favor levels 0..50 map to displayed trust 0..100%; >100% is capped.
        frames = char.get('favorKeyFrames') or []
        _require(frames and frames[-1]['level'] == 50, 'Unsupported trust attribute scale')
        trust = interpolate(frames, min(100, progress.favor_percent) / 2)
        bounds = {k: [v + trust.get(k, 0)] * 2 for k, v in attrs.items()}
    return bounds, unknown


def unlocked(candidate, progress):
    c = candidate.get('unlockCondition', {})
    phase = {'PHASE_0': 0, 'PHASE_1': 1, 'PHASE_2': 2}.get(c.get('phase'))
    return (phase is not None and (progress.elite > phase or progress.elite == phase
            and progress.level >= c['level']) and progress.potential - 1 >= candidate.get('requiredPotentialRank', 0))


def equipment_effects(operator_id, spec, identity, progress, equipment, metadata):
    slot = spec.get('requirements', {}).get('module', 0)
    _require(not slot or slot in identity.modules, 'Unknown required equipment slot')
    selected = identity.modules[slot] if slot else progress.default_equip_id
    result = {'selected': selected, 'attributes': {}, 'talents': {}, 'trait': {}, 'unknown': []}
    if selected is None:
        result['unknown'].append('equipment:selection_unknown')
        return result
    _require(selected in metadata.get('charEquip', {}).get(operator_id, []), 'Equipment belongs to another operator')
    if metadata['equipDict'][selected].get('charEquipOrder') == 0:
        return result
    entry = metadata['equipDict'][selected]
    _require(unlocked({'unlockCondition': {'phase': entry['unlockEvolvePhase'],
                                          'level': entry['unlockLevel']}}, progress),
             'Selected equipment is not unlocked at this operator phase/level')
    training = (progress.modules or {}).get(selected)
    _require(training is not None and training.unlocked is True and training.level is not None,
             'Selected equipment progression is unknown')
    _require(selected in equipment, 'Selected equipment combat source missing')
    phase = next((p for p in equipment[selected]['phases'] if p['equipLevel'] == training.level), None)
    _require(phase is not None, 'Selected equipment level not in combat source')
    result['attributes'] = blackboard(phase['attributeBlackboard'])
    for part in phase['parts']:
        if part.get('isToken') or part.get('validInGameTag') or part.get('validInMapTag'):
            result['unknown'].append('equipment:conditional_or_token_part')
            continue
        for group in ('overrideTraitDataBundle', 'addOrOverrideTalentDataBundle'):
            candidates = [c for c in part.get(group, {}).get('candidates') or [] if unlocked(c, progress)]
            if not candidates:
                continue
            picked = max(candidates, key=lambda c: c.get('requiredPotentialRank', 0))
            if picked.get('validModeIndices'):
                result['unknown'].append('equipment:mode_conditional_talent')
                continue
            b = blackboard(picked.get('blackboard'))
            if group == 'overrideTraitDataBundle':
                result['trait'].update(b)
            else:
                index = picked.get('talentIndex')
                if type(index) is int and index >= 0:
                    result['talents'][index] = b
                else:
                    result['unknown'].append('equipment:additional_talent')
    return result


def operator_talents(char, progress, module):
    result = []
    for index, talent in enumerate(char.get('talents') or []):
        candidates = [c for c in talent['candidates'] if unlocked(c, progress)]
        if candidates:
            b = blackboard(max(candidates, key=lambda c: (
                c['unlockCondition']['phase'], c['unlockCondition']['level'],
                c.get('requiredPotentialRank', 0)))['blackboard'])
            result.append(module['talents'].get(index, b))
    return result


def skill_behavior(skill_id, level, char):
    """Small reviewed dispatch: blackboard names alone do not define behavior."""
    b = blackboard(level.get('blackboard'))
    kind = 'arts' if char['profession'] == 'CASTER' else 'healing' if char['profession'] == 'MEDIC' else 'physical'
    result = {'damage_type': kind, 'attack_up': 0, 'attack_scale': 1, 'hits': 1,
              'targets': 1, 'interval_add': 0, 'interval_scale': 1., 'interval_override': None,
              'speed_add': 0, 'block_add': 0, 'ammo_per_attack': 1,
              'mode': 'duration', 'self_heal_ratio': 0, 'self_heal_per_hit': 0, 'defense_up': 0,
              'flat_penetration': 0, 'normal_attack': True, 'passive': False,
              'ground_block': True, 'healable': True, 'generates_dp': False,
              'global_skill_range': False, 'range_forward_extend': 0,
              'air_target_normal': False, 'air_target_skill': False,
              'unknown': [], 'sp': copy.deepcopy(level['spData']), 'duration': level['duration'],
              'automatic': level.get('skillType') == 'AUTO'}
    if skill_id == 'skchr_f12yin_2':
        result.update(mode='permanent', attack_up=b['atk'], block_add=b['block_cnt'],
                      targets=2, defense_up=b['def'],
                      self_heal_ratio=b['hp_recovery_per_sec_by_max_hp_ratio'])
    elif skill_id == 'skchr_huang_2':
        result.update(mode='permanent', attack_up=b['atk'], defense_up=b['def'], targets=3)
    elif skill_id == 'skchr_angel_3':
        result.update(attack_scale=b['attack@atk_scale'], hits=int(b['attack@times']),
                      interval_add=b['base_attack_time'],
                      air_target_normal=True, air_target_skill=True)
    elif skill_id == 'skchr_amgoat_2':
        result.update(mode='next_attack', attack_scale=b['atk_scale'] + b['atk_scale_2'],
                      packets_skill=[b['atk_scale'], b['atk_scale_2']],
                      resistance_debuff=b['magic_resistance'], debuff_duration=b['duration'],
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('splash:secondary_targets_not_simulated')
    elif skill_id == 'skchr_amgoat_3':
        result.update(attack_up=b['atk'], interval_add=b['base_attack_time'],
                      targets=int(b['attack@max_target']),
                      air_target_normal=True, air_target_skill=True)
    elif skill_id in ('skchr_logos_1', 'skchr_logos_3'):
        result.update(attack_up=b['atk'], targets=int(b.get('attack@max_target', 1)),
                      air_target_normal=True, air_target_skill=True)
        if skill_id == 'skchr_logos_1':
            result.update(mode='permanent')
            result['unknown'].append('logos:execution_aura_not_simulated')
        result['unknown'].append('logos:extra_hits_elemental_damage_and_debuffs_not_simulated')
    elif skill_id == 'skchr_wisdel_3':
        result.update(mode='ammo', attack_up=b['atk'], attack_scale=b['attack@atk_scale_3'],
                      interval_add=b['base_attack_time'], ammo=int(b['attack@trigger_time']))
        result['unknown'].append('wisadel:summons_and_marks_not_simulated')
    elif skill_id == 'skchr_agoat2_1':
        result.update(mode='permanent', attack_up=b['atk'], targets=2)
        result['unknown'].append('elemental_healing_and_regeneration_not_simulated')
    elif skill_id == 'skchr_cgbird_3':
        result.update(attack_up=b['atk'], targets=3)
        result['unknown'].append('sanctuary_resistance_dodge_and_phantoms_not_simulated')
    elif skill_id == 'skchr_shu_1':
        result.update(mode='conditional_heal', damage_type='healing', attack_scale=b['heal_scale'])
        result['unknown'].append('shu:heal_threshold_sowing_and_team_buffs_not_simulated')
    elif skill_id == 'skchr_clemnt_1':
        result.update(mode='next_attack', attack_scale=b['atk_scale'], erosion_ratio=b['ep_damage_ratio'])
    elif skill_id == 'skchr_clemnt_2':
        result.update(attack_scale=b['attack@aoe_atk_scale'], speed_add=b['attack_speed'],
                      targets=int(b['attack@max_target']), control_events=[
                          {'trigger': 'field', 'kind': 'slow', 'duration': 'contact',
                           'ratio': 1 + b['attack@move_speed'], 'condition': 'target_in_vortex'}],
                      vortex={'erosion_per_second': b['attack@water_element'],
                              'physical_scale_per_second': b['attack@physical_atk_scale']})
        result['unknown'].append('clemnt:banishment_pod_vortex_erosion_and_displacement_not_simulated')
    elif skill_id == 'skchr_clemnt_3':
        result.update(mode='ammo', attack_scale=b['attack@atk_scale'],
                      targets=int(b['attack@max_target']), ammo=int(b['trigger_time']),
                      erosion_ratio=b['attack@ep_damage_ratio'], ammo_trigger='erosion',
                      erosion_rocket={'physical_scale': b['s3_atk_scale'],
                                      'elemental_scale': b['ep_damage_scale'], 'ticks': 3,
                                      'interval': 1., 'lifetime': b['projectile_life_time']})
        result['unknown'].append('clemnt:global_erosion_sources_bombardment_overlap_and_secondary_targets_not_simulated')
    elif skill_id in ('skchr_haruka_1', 'skchr_haruka_2', 'skchr_haruka_3'):
        # Trait: normal attacks are arts; an active skill heals for 75% attack.
        result.update(damage_type='healing', damage_type_normal='arts', attack_scale=.75)
        if skill_id == 'skchr_haruka_1':
            result.update(speed_add=b['attack_speed'])
            result['unknown'].append('haruka:bubble_shield_and_retarget_not_simulated')
        elif skill_id == 'skchr_haruka_2':
            result.update(targets=1 + int(b['attack@max_target_heal_add']),
                          permanent_after_activations=2,
                          second_use_attack_up=b.get('atk', 0.0))
            result['unknown'].append(
                'haruka:heal_conversion_damage_and_bubble_shield_not_simulated')
        else:
            result.update(attack_up=b['atk'], interval_add=b['base_attack_time'], control_events=[
                {'trigger': 'reactive', 'kind': 'levitate', 'duration': b['levitate_duration'],
                 'condition': 'enemy_attacks_friendly_bubble'}])
            result['unknown'].append('haruka:bubble_targeting_periodic_arts_and_shield_resistance_not_simulated')
    elif skill_id in ('skchr_sbell2_1', 'skchr_sbell2_2', 'skchr_sbell2_3'):
        # Trait: no normal attack; active skills deal area arts damage.
        result.update(normal_attack=False, air_target_skill=True)
        if skill_id == 'skchr_sbell2_1':
            result.update(mode='next_attack', attack_scale=b['atk_scale'],
                          control_events=[{'trigger': 'hit', 'kind': 'cold', 'duration': b['cold']}])
            result['unknown'].append('sbell2:push_and_snow_spread_not_simulated')
        elif skill_id == 'skchr_sbell2_2':
            result.update(mode='permanent', attack_scale=b['attack@atk_scale_s2'])
            result['unknown'].append('sbell2:snow_stacking_cold_freeze_and_tile_damage_not_simulated')
        else:
            result.update(attack_up=b['atk'], speed_add=b['attack_speed'],
                          attack_scale=b['attack@atk_scale_s3'],
                          flat_penetration=b['magic_resist_penetrate_fixed'])
            result['unknown'].append('sbell2:attraction_and_snow_acceleration_not_simulated')
        result['unknown'].append('sbell2:area_target_count_not_simulated')
    elif skill_id == 'skchr_aglna2_1':
        # Passive but time-limited: active from deployment for the skill duration.
        result.update(mode='duration', passive=True, automatic=True, ground_block=False,
                      air_target_skill=True, attack_up=b['atk'], targets=int(b['attack@max_target']))
        result['unknown'].append('aglna2:talent_extra_arts_damage_and_liftoff_not_simulated')
        result['unknown'].append('aglna2:post_duration_landing_state_not_simulated')
    elif skill_id == 'skchr_aglna2_2':
        result.update(damage_type='arts', damage_type_normal='physical', ground_block=False,
                      air_target_skill=True, attack_up=b['atk'], interval_add=b['base_attack_time'],
                      targets=int(b['attack@max_target']), control_events=[
                          {'trigger': 'skill', 'kind': 'levitate', 'duration': b['buff_duration_levitate'],
                           'condition': 'target_in_glide_sweep'}])
        result['unknown'].append('aglna2:glide_sweep_geometry_groundbind_and_slide_not_simulated')
    elif skill_id == 'skchr_aglna2_3':
        result.update(mode='ammo', attack_up=b['atk'], attack_scale=b['attack@atk_scale'],
                      targets=int(b['attack@max_walk_target']), ground_block=False,
                      air_target_skill=True, ammo=int(b['attack@trigger_time']))
        result['control_events'] = [{'trigger': 'skill', 'kind': 'slow', 'duration': 'skill',
                                    'ratio': 1 + b['move_speed'], 'condition': 'flying_target_in_range'}]
        result['unknown'].append(
            'aglna2:air_protection_dash_flying_slow_and_extra_flying_target_not_simulated')
    elif skill_id == 'skcom_assist_cost[2]':
        result.update(mode='cost', block_add=-1, targets=0, cost_gain=b['value'], generates_dp=True)
    elif skill_id == 'skchr_angel2_2':
        result.update(mode='ammo', attack_scale=b['attack@atk_scale'],
                      interval_add=b['base_attack_time'], ammo=int(b['attack@trigger_time']),
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('angel2:ally_aspd_steal_bonus_ammo_barrier_and_hp_drain_not_simulated')
    elif skill_id == 'skchr_angel2_3':
        result.update(mode='ammo', attack_up=b['atk'], attack_scale=b['attack@atk_scale'],
                      hits=5, ammo=int(b['attack@trigger_time']), ammo_per_attack=5,
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('angel2:delivery_redeploy_splash_ammo_talent_and_hp_drain_not_simulated')
    elif skill_id == 'skchr_lemuen_1':
        result.update(mode='ammo', attack_scale=b['attack@atk_scale'],
                      targets=2, ammo=int(b['attack@trigger_time']),
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('lemuen:wanted_debuff_and_delayed_talent_ammo_not_simulated')
    elif skill_id == 'skchr_lemuen_2':
        result.update(mode='ammo', attack_up=b['atk'], speed_add=b['attack_speed'],
                      attack_scale=b['attack@main_atk_scale'], ammo=int(b['attack@trigger_time']),
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('lemuen:wanted_snipe_ramp_dodge_ignore_and_global_lock_not_simulated')
    elif skill_id == 'skchr_archet_2':
        result.update(mode='next_attack', attack_scale=b['atk_scale'], hits=int(b['times']),
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('archet:ricochet_secondary_targets_and_sp_talent_not_simulated')
    elif skill_id == 'skchr_archet_3':
        result.update(attack_up=b['atk'], hits=int(b['attack@times']),
                      targets=int(b['attack@max_target']),
                      range_forward_extend=int(b['ability_range_forward_extend']),
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('archet:sniper_sp_aura_and_shield_talent_not_simulated')
    elif skill_id == 'skchr_chen2_3':
        result.update(mode='ammo', attack_up=b['atk'], attack_scale=1.5, hits=2,
                      ammo=int(b['attack@trigger_time']), ammo_per_attack=2,
                      air_target_normal=True, air_target_skill=True,
                      control_events=[{'trigger': 'hit', 'kind': 'slow',
                                       'duration': b['attack@projectile_life_time'],
                                       'ratio': 1 + b['attack@move_speed'],
                                       'condition': 'ground_target'}])
        result['unknown'].append('chen2:sticky_liquid_def_debuff_ammo_save_rng_and_aoe_targets_not_simulated')
    elif skill_id == 'skchr_mcnist_1':
        result.update(mode='ammo', attack_scale=b['attack@atk_scale'],
                      hits=int(b['attack@times']), interval_add=b['base_attack_time'],
                      ammo=int(b['attack@trigger_time']),
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('mcnist:aoe_splash_targets_and_summon_barrier_not_simulated')
    elif skill_id == 'skchr_mcnist_3':
        result.update(damage_type='arts', damage_type_normal='physical',
                      attack_up=b['atk'], attack_scale=b['attack@atk_scale'],
                      interval_add=b['base_attack_time'],
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('mcnist:cross_aoe_summon_charge_and_weaken_not_simulated')
    elif skill_id == 'skchr_oblvns_1':
        packets = [b['atk_scale'], b['atk_scale_2'], b['atk_scale_3'], b['atk_scale_4'],
                   b['atk_scale_5'], b['atk_scale_6'], b['atk_scale_7'], b['atk_scale_8']]
        result.update(mode='next_attack', damage_type='arts', damage_type_normal='physical',
                      attack_scale=sum(packets), packets_skill=packets,
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('oblvns:lord_ranged_penalty_note_penetration_and_fever_not_simulated')
    elif skill_id == 'skchr_oblvns_3':
        scale = b['attack@atk_scale']
        result.update(damage_type='arts', damage_type_normal='physical',
                      attack_scale=scale, targets=2,
                      packets_skill=[(scale, 'physical'), (scale, 'physical'),
                                     (scale, 'arts'), (scale, 'arts')],
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('oblvns:lord_ranged_penalty_note_tracking_penetration_and_fever_not_simulated')
    elif skill_id == 'skchr_ascln_1':
        result.update(mode='next_attack', attack_scale=b['atk_scale'], hits=2, ground_block=False)
        result['unknown'].append('ascln:aoe_targets_talent_slow_dot_and_dodge_not_simulated')
    elif skill_id == 'skchr_kalts2_2':
        result.update(mode='ammo', damage_type='true', damage_type_normal='healing',
                      normal_attack=False, attack_up=b['atk'],
                      attack_scale=b['attack@atk_scale'], heal_scale_skill=b['attack@heal_scale'],
                      heal_targets=3, ammo=int(b['attack@trigger_time']),
                      air_target_skill=True,
                      control_events=[{'trigger': 'hit', 'kind': 'slow',
                                       'duration': b['attack@sluggish'], 'ratio': 'sluggish'}])
        result['unknown'].append('kalts2:airborne_block_aoe_splash_and_shield_regen_talent_not_simulated')
    elif skill_id == 'skchr_kalts2_3':
        result.update(damage_type='healing', damage_type_normal='healing',
                      attack_up=b['atk'], interval_add=b['base_attack_time'], targets=2)
        result['unknown'].append('kalts2:tactical_anchor_redeploy_and_shield_regen_talent_not_simulated')
    elif skill_id == 'skchr_monstr_2':
        result.update(damage_type='healing', damage_type_normal='healing',
                      targets=3, attack_scale=(1 + .75 + .75 * .75) / 3)
        result['unknown'].append('monstr:reconstructor_extra_jump_atk_aura_and_aspd_buff_not_simulated')
    elif skill_id == 'skchr_demkni_1':
        result.update(mode='conditional_heal', damage_type='healing', attack_scale=b['heal_scale'])
        result['unknown'].append('demkni:heal_threshold_charge_stacking_and_sp_talent_not_simulated')
    elif skill_id == 'skchr_demkni_3':
        result.update(damage_type='healing', damage_type_normal='physical',
                      attack_scale=b['attack@heal_scale'], interval_override=1., targets=3)
        result['unknown'].append('demkni:calcification_aoe_slow_arts_amp_and_sp_talent_not_simulated')
    elif skill_id == 'skchr_cerber_2':
        result.update(interval_scale=b['base_attack_time'],
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('cerber:highest_def_targeting_and_solo_talent_not_simulated')
    elif skill_id == 'skchr_blaze2_3':
        result.update(mode='ammo', attack_up=b['atk'], interval_add=b['base_attack_time'],
                      ammo=int(b['attack@trigger_time']),
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('blaze2:burn_burst_bonus_ammo_recover_aoe_targets_and_hp_drain_not_simulated')
    elif skill_id == 'skchr_ela_3':
        result.update(mode='ammo', attack_up=b['atk'], interval_add=b['base_attack_time'],
                      ammo=int(b['attack@trigger_time']),
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('ela:mine_fragile_sluggish_and_crit_rng_not_simulated')
    elif skill_id == 'skchr_ines_2':
        result.update(attack_up=b['atk'], generates_dp=True, cost_per_attack=b['cost'],
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('ines:first_hit_root_atk_aspd_steal_stealth_and_invis_reveal_not_simulated')
    elif skill_id == 'skchr_closur_2':
        result.update(attack_up=b['atk'], targets=int(b['attack@max_target']),
                      generates_dp=True, cost_gain=b['cost'] + b['cost_period'],
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('closur:command_center_reinforcement_def_block_buff_and_cost_refund_not_simulated')
    elif skill_id == 'skchr_closur_3':
        result.update(attack_scale=b['attack@atk_scale'], interval_add=b['base_attack_time'],
                      generates_dp=True, cost_gain=b['cost_period'],
                      air_target_normal=True, air_target_skill=True)
        result['unknown'].append('closur:reinforcement_range_target_ramp_and_stacking_slow_not_simulated')
    elif skill_id == 'skchr_whitw2_3':
        result.update(attack_up=b['atk'], hits=1 + int(b['attack@cnt']),
                      global_skill_range=True,
                      funnel_ramp={'init': .2, 'delta': .15, 'max': 1.1},
                      air_target_normal=True, air_target_skill=True,
                      control_events=[{'trigger': 'skill', 'kind': 'fear',
                                       'duration': b['attack@fear']}])
        result['unknown'].append('whitw2:drone_travel_aoe_dot_slow_and_time_talent_not_simulated')
    elif skill_id == 'skchr_gdglow_3':
        result.update(attack_up=b['atk'], hits=1 + int(b['attack@cnt']),
                      global_skill_range=True,
                      funnel_ramp={'init': .2, 'delta': .15, 'max': 1.1},
                      air_target_normal=True, air_target_skill=True,
                      control_events=[{'trigger': 'hit', 'kind': 'slow',
                                       'duration': b['attack@sluggish'], 'ratio': 'sluggish'}])
        result['unknown'].append('gdglow:drone_explosion_rng_and_retarget_not_simulated')
    elif skill_id == 'skchr_leizi2_1':
        result.update(mode='next_attack', normal_attack=False, ground_block=False,
                      attack_scale=b['attack@atk_scale_s1'],
                      trait_ramp={'max_atk_up': 2., 'ramp_seconds': 40., 'skill_multiplier': 1.})
        result['unknown'].append('leizi2:charge_trait_retention_random_lightning_and_frighten_not_simulated')
    elif skill_id == 'skchr_leizi2_2':
        result.update(normal_attack=False, ground_block=False, air_target_skill=True,
                      attack_scale=b['attack@atk_scale_s2'], targets=int(b['attack@max_target_s2']),
                      trait_ramp={'max_atk_up': 2., 'ramp_seconds': 40., 'skill_multiplier': 1.})
        result['unknown'].append('leizi2:ground_tile_extension_lightning_atk_stacking_and_frighten_not_simulated')
    elif skill_id == 'skchr_leizi2_3':
        result.update(normal_attack=False, ground_block=False, air_target_skill=True,
                      attack_scale=b['attack@atk_scale_s3'], interval_add=b['base_attack_time'],
                      trait_ramp={'max_atk_up': 2., 'ramp_seconds': 40., 'skill_multiplier': 1.})
        result['unknown'].append('leizi2:current_bounce_arts_dot_and_frighten_rng_not_simulated')
    elif skill_id == 'skchr_mlynar_3':
        result.update(normal_attack=False, ground_block=False, air_target_skill=True,
                      attack_scale=b['attack@atk_scale'], targets=int(b['attack@max_target']),
                      trait_ramp={'max_atk_up': 2., 'ramp_seconds': 40., 'skill_multiplier': b['trait_up']})
        result['unknown'].append('mlynar:kill_trait_decay_talent_scale_taunt_and_true_damage_not_simulated')
    elif skill_id == 'skchr_nymph_2':
        result.update(mode='next_attack', damage_type='arts', attack_scale=b['atk_scale'],
                      necrosis_ratio=b['ep_damage_ratio'],
                      air_target_normal=True, air_target_skill=True,
                      control_events=[{'trigger': 'hit', 'kind': 'fear', 'duration': b['fear']}])
        result['unknown'].append('nymph:splash_secondary_target_burst_dot_talent_and_atk_stacking_not_simulated')
    elif skill_id == 'skchr_cello_1':
        result.update(mode='next_attack', damage_type='arts', normal_attack=False,
                      attack_scale=b['atk_scale'], necrosis_atk_ratio=b['ep_damage_ratio'],
                      necrosis_skip_during_burst=True, air_target_skill=True)
        result['unknown'].append('cello:passive_aura_necrosis_amp_and_target_switching_not_simulated')
    elif skill_id == 'skchr_cello_3':
        result.update(damage_type='arts', damage_type_normal='arts',
                      attack_up=b['atk'], interval_override=1., skill_only_aura=True,
                      necrosis_atk_ratio=.1, necrosis_aura_scale_delta=b['scale_delta_to_one'],
                      air_target_normal=True, air_target_skill=True,
                      control_events=[{'trigger': 'hit', 'kind': 'slow', 'duration': .2,
                                       'ratio': 'sluggish'}])
        result['unknown'].append('cello:s3_team_hp_atk_def_buffs_and_aoe_targets_not_simulated')
    elif skill_id == 'skchr_skadi2_2':
        result.update(mode='permanent', damage_type='healing', damage_type_normal='healing',
                      normal_attack=False, healing_per_sec_ratio=b['attack@atk_to_hp_recovery_ratio'],
                      targets=4)
        result['unknown'].append('skadi2:inspire_atk_def_buff_and_seaborn_range_extension_not_simulated')
    elif skill_id == 'skchr_chen3_3':
        result.update(damage_type='arts', damage_type_normal='arts',
                      attack_scale=b['attack@atk_scale'], hits=3,
                      targets=int(b['attack@max_target']))
        result['unknown'].append('chen3:initial_wave_hp_ratio_weakness_damage_and_dodge_heal_not_simulated')
    elif skill_id == 'skchr_etlchi_2':
        result.update(attack_scale=b['atk_scale'], interval_override=b['interval'],
                      targets=2, healable=False, self_heal_per_hit=50.)
        result['unknown'].append('etlchi:second_ally_scythe_hp_steal_dot_and_unhealable_reaper_not_simulated')
    elif skill_id == 'skchr_etlchi_3':
        result.update(attack_up=b['atk'], speed_add=b['attack_speed'],
                      targets=2, healable=False, self_heal_per_hit=50.)
        result['unknown'].append('etlchi:heart_candle_shared_hp_loss_dot_and_unhealable_reaper_not_simulated')
    else:
        return None
    _require(result['hits'] >= 1 and result['targets'] >= 0, 'Invalid supported attack multiplicity')
    return result


# Human-readable model intent for the dashboard and review. Every modeled skill
# needs an entry here; the coverage test fails when the two drift apart.
SKILL_MODEL_NOTES = {
    'skchr_f12yin_2': '永久：攻击、防御与阻挡提升，多目标攻击并按最大生命比例自回。',
    'skchr_huang_2': '永久：攻击与防御提升，攻击多个目标。',
    'skchr_angel_3': '多段攻击：每段伤害按倍率结算，攻击间隔按技能值调整。',
    'skchr_amgoat_2': '下次攻击：两段伤害，先降低目标法抗再结算第二段；溅射次要目标未建模。',
    'skchr_amgoat_3': '持续：攻击力提升、攻击间隔缩短，攻击多个目标。',
    'skchr_logos_1': '永久：攻击力提升；处决光环、额外元素伤害与减益未建模。',
    'skchr_logos_3': '持续：攻击力提升，攻击多个目标；额外元素伤害与减益未建模。',
    'skchr_wisdel_3': '弹药型：攻击力提升，每发按倍率结算；召唤物与标记爆炸未建模。',
    'skchr_agoat2_1': '永久：攻击力提升、治疗两个目标；元素治疗与再生未建模。',
    'skchr_cgbird_3': '持续：攻击力提升、治疗三个目标；圣域抗性、闪避与幻影未建模。',
    'skchr_shu_1': '条件治疗：治疗量按技能倍率结算；阈值播种与团队增益未建模。',
    'skchr_clemnt_1': '下次攻击：物理伤害倍率提升，按实际伤害积累侵蚀，计算爆发、冷却和永久减防；天赋随机效果未建模。',
    'skchr_clemnt_2': '持续：范围扩大、攻击速度提升，对多名地面敌人造成范围物理伤害；放逐舱、漩涡与侵蚀未建模。',
    'skchr_clemnt_3': '物理攻击积累侵蚀；仅爆发触发轰炸时消耗弹药，分别结算三次延迟物理与元素伤害；全场其他目标与轰炸位置竞争未建模。',
    'skchr_haruka_1': '治疗：治疗量为攻击力的固定比例，攻击速度提升；浮泡庇护与目标转移未建模。',
    'skchr_haruka_2': '治疗：治疗目标数增加，第二次开启起永久持续并获得攻击力加成；治疗转伤害与浮泡庇护未建模。',
    'skchr_haruka_3': '治疗：攻击力提升、攻击间隔缩短；攻击浮泡后浮空为独立条件情景，浮空持续伤害与庇护倍率未建模。',
    'skchr_sbell2_1': '瞬发范围法术伤害，可充能；命中后寒冷、重复寒冷触发冻结及冻结减法抗已建模；推动与积雪扩散未建模；通常不攻击。',
    'skchr_sbell2_2': '永久范围法术攻击；积雪层数、寒冷、冻结与地块伤害未建模；通常不攻击。',
    'skchr_sbell2_3': '持续范围法术攻击，攻击力与攻击速度提升、无视部分法抗；诱导与积雪加速未建模；通常不攻击。',
    'skchr_aglna2_1': '限时被动：部署后起飞并计时，攻击力提升、攻击两个目标；时限结束后的落地状态、天赋额外法术伤害与失重未建模。',
    'skchr_aglna2_2': '持续法术多目标攻击；掠过目标的浮空为独立条件情景，计算免疫与重量；缚地和滑翔轨迹未建模。',
    'skchr_aglna2_3': '弹药型：物理多目标攻击；对空庇护、冲刺、飞行减速与额外飞行目标未建模。',
    'skcom_assist_cost[2]': '回费：每次攻击获得费用，阻挡降低。',
    'skchr_angel2_2': '弹药型对空物理：缩短攻击间隔并按倍率结算 35 发弹药；偷取友方攻速、额外弹药、屏障与生命流失未建模。',
    'skchr_angel2_3': '弹药型对空物理：攻击力提升，每次 5 连击消耗 5 发弹药（共 50 发）；投递坐标重部署、弹药天赋与生命流失未建模。',
    'skchr_lemuen_1': '攻回弹药型对空物理：双目标高倍率射击；通缉增伤与延迟弹药上限天赋未建模。',
    'skchr_lemuen_2': '弹药型对空物理：攻击力与攻速提升，按保底主倍率结算弹药；通缉蓄力增伤、无视闪避与全图索敌未建模。',
    'skchr_archet_2': '攻回充能对空物理：5 连击按倍率结算；弹射次要目标与狙击回技天赋未建模。',
    'skchr_archet_3': '攻回持续对空物理：射程前伸 1 格，双目标 3 连击并提升攻击力；狙击回技与护盾天赋未建模。',
    'skchr_chen2_3': '弹药型对空物理：攻击力翻倍并全范围触发 150% 特性，每次 2 连击消耗 2 发弹药，对地面命中施加减速；粘液减防、省弹概率与群攻目标数未建模。',
    'skchr_mcnist_1': '攻回弹药型对空物理：3 阻挡远程重装，间隔增大并按 5 连击结算 3 发弹药；溅射多目标与召唤物屏障未建模。',
    'skchr_mcnist_3': '持续对空法术：3 阻挡远程重装，攻击力大幅提升、间隔增大并转为法术伤害；十字溅射与召唤物冲锋虚弱未建模。',
    'skchr_oblvns_1': '攻回下次攻击对空法术：依次结算 8 段衰减音符法术伤害；领主远程衰减、音符穿透与 Fever 未建模。',
    'skchr_oblvns_3': '攻回持续对空物法双修：扩范围双目标，每次攻击结算 2 段物理与 2 段法术音符；领主远程衰减、音符穿透与 Fever 未建模。',
    'skchr_ascln_1': '自动下次攻击物理：不阻挡地面，2 连击高倍率输出；群攻目标数、天赋减速法伤与闪避未建模。',
    'skchr_kalts2_2': '常态医疗、技能弹药对空真伤：10 发真伤弹药并施加停顿与范围治疗；起飞阻挡、溅射与护盾增益治疗未建模。',
    'skchr_kalts2_3': '持续常态医疗：攻击力大幅提升、间隔显著缩短并额外治疗 1 个目标；战术锚点位移与护盾增益治疗未建模。',
    'skchr_monstr_2': '持续常态链奶：按 3 目标衰减均值估算链式治疗；重构体额外跳跃、攻击光环与攻速增益未建模。',
    'skchr_demkni_1': '条件治疗：3 阻挡奶盾，按技能倍率结算治疗；血量阈值、叠层与回技天赋未建模。',
    'skchr_demkni_3': '持续范围治疗：3 阻挡奶盾，每秒按倍率治疗；范围减速、法伤易伤与回技天赋未建模。',
    'skchr_cerber_2': '持续对空法术：攻击间隔按技能倍率大幅缩短，并接入第一天赋按敌方防御追加法伤；优先高防索敌与孤立天赋未建模。',
    'skchr_blaze2_3': '弹药型对空法术：攻击力提升、攻击间隔大幅缩短的 25 发弹药；灼燃额外真/元素伤、弹药回复与生命流失未建模。',
    'skchr_ela_3': '弹药型对空物理：攻击力提升、攻击间隔缩短的 40 发弹药；地雷脆弱停顿与暴击概率未建模。',
    'skchr_ines_2': '战斗回费对空物理：持续期间提升攻击力且每次攻击产费；首击束缚、偷攻速、隐匿与反隐未建模。',
    'skchr_closur_2': '高台战斗回费对空物理：双目标攻击并立即及持续回费；指挥中心援军、加防阻挡与部署返费未建模。',
    'skchr_closur_3': '高台战斗回费对空物理：缩短间隔高倍率射击并持续回费；援军扩展射程、目标数递增与叠加迟钝未建模。',
    'skchr_whitw2_3': '全图对空法术：3 浮游单元按特性倍率递增输出，开技能施加恐惧；浮游飞行时间、范围减速灼伤与驻场天赋未建模。',
    'skchr_gdglow_3': '全图对空法术：3 浮游单元按特性倍率递增输出并接入第二天赋无视法抗，命中施加停顿；浮游自爆概率与换目标未建模。',
    'skchr_leizi2_1': '充能地面物理：解放者常态不攻击不阻挡，按待机时间蓄力提升攻击力；充能保蓄力、随机落雷与战栗未建模。',
    'skchr_leizi2_2': '持续对空物理：解放者常态不攻击不阻挡，按待机蓄力多目标输出；地面延伸射程、落雷叠攻与战栗未建模。',
    'skchr_leizi2_3': '持续对空物理：解放者常态不攻击不阻挡，按待机蓄力高倍率慢速输出；电流反弹法伤与战栗概率未建模。',
    'skchr_mlynar_3': '持续对空物理：解放者常态不攻击不阻挡，技能期特性蓄力翻倍多目标输出；击杀衰减、天赋倍率、嘲讽与真伤未建模。',
    'skchr_nymph_2': '充能对空法术：高倍率法伤并按实际伤害积累凋亡损伤（爆发结算持续元素伤），命中施加恐惧；溅射、天赋额外元素伤与叠攻未建模。',
    'skchr_cello_1': '自动对空法术：通常不攻击，对未爆发目标造成法术伤害并按攻击力比例积累凋亡损伤；常态光环、易伤与切换目标未建模。',
    'skchr_cello_3': '持续对空凋亡光环：停止普攻，按提升后的攻击力与天赋系数每秒积累凋亡损伤并施加停顿；友方血攻防增益与群攻目标数未建模。',
    'skchr_skadi2_2': '永久常态持续治疗：吟游者不攻击敌人，按攻击力比例每秒恢复范围内友军生命；攻防鼓舞与海嗣延展未建模。',
    'skchr_chen3_3': '持续地面法术：1 阻挡近战副输出，4 目标 3 连击高倍率法伤；起手剑气百分比伤害、弱点与闪避自回未建模。',
    'skchr_etlchi_2': '持续绝食近战物理：无法被友方治疗，固定 0.5 秒周期高倍率物理输出并按命中自回；友方血镰、偷血与法术流血未建模。',
    'skchr_etlchi_3': '持续绝食近战物理：无法被友方治疗，大幅提升攻击力与攻速并按命中自回；心烛联动掉血与流血天赋未建模。',
}


def enemy_behavior(enemy, graph):
    b = blackboard(enemy.get('talent_blackboard'))
    result = {'kind': 'ordinary', 'unknown': [], 'revive_ratio': 0}
    if enemy.get('motion', enemy.get('data', {}).get('motion')) == 'FLY':
        result['block_cost'] = 0
    # Bind an event adapter to data-owned environment and enemy identity.
    try:
        env = active_environment(graph)
    except BattleSolverError:
        env = None
    env_id = env['id'] if env else None
    if env_id == 'env_044_act52side' and enemy['id'] in ('enemy_10220_kljbp', 'enemy_10220_kljbp_2'):
        result.update(kind='basin', initial_stacks=int(b['fireseedAbility.init_stack_cnt']),
            max_stacks=int(b['fireseedAbility.max_stack_cnt']),
            hits_per_stack=int(b['kljbp_t.atk_cnt']), reduction_per_stack=b['fireseedAbility.damage_resistance'],
            attack_per_stack=b['fireseedAbility.atk'], stun_duration=b['over_fireseed.duration'])
        _require(result['hits_per_stack'] > 0 and 0 <= result['initial_stacks'] <= result['max_stacks']
                 and 0 <= result['max_stacks'] * result['reduction_per_stack'] <= 1,
                 'Unsupported basin mechanic parameters')
        result['unknown'].append('ambient_matrix_absorption_and_energy_field_not_simulated')
    elif env_id == 'env_044_act52side' and enemy['id'] == 'enemy_10212_klhz':
        result.update(kind='matrix')
        result['unknown'].append('absorption_into_friendly_units_and_SP_gain_not_simulated')
    elif env_id == 'env_044_act52side' and enemy['id'] == 'enemy_10218_klxl_2':
        result['unknown'].append('censer:matrix_consumption_channel_damage_and_field_sharing_not_simulated')
    elif env_id == 'env_044_act52side' and enemy['id'] == 'enemy_10217_klljs_2':
        result['unknown'].append('apprentice:periodic_matrix_summons_not_simulated')
    elif env_id == 'env_044_act52side' and enemy['id'] == 'enemy_10219_klhjdd_2':
        result.update(kind='stored_matrix', initial_stacks=int(b['fireseedAbility.init_stack_cnt']),
                      max_stacks=int(b['fireseedAbility.max_stack_cnt']),
                      reduction_per_stack=b['fireseedAbility.damage_resistance'])
        result['unknown'].append('armor:external_matrix_absorption_overload_splash_and_attack_speed_not_simulated')
    elif env_id == 'env_044_act52side' and enemy['id'] in ('enemy_1594_presaint', 'enemy_1594_presaint_now'):
        result.update(kind='two_phase_matrix',
            initial_stacks=int(b['fireseedAbility.init_stack_cnt']),
            reduction_per_stack=b['fireseedAbility.damage_resistance'],
            revive_ratio=1 + b['Reborn.max_hp'] / enemy['attributes']['maxHp'],
            revive_delay=b['Reborn.duration'],
            revive_defense_add=b['Reborn.def'],
            revive_resistance_add=b['Reborn.magic_resistance'],
            revive_invulnerability=b['Reborn.invi_duration'],
            revive_stacks=int(b['fireseedAbility.init_stack_cnt_2']))
        _require(0 <= result['initial_stacks'] * result['reduction_per_stack'] < 1
                 and 0 <= result['revive_stacks'] * result['reduction_per_stack'] < 1,
                 'Unsupported boss matrix reduction')
        result['unknown'].append('presaint:external_matrix_absorption_overload_burn_aoe_stun_and_enemy_attacks_not_simulated')
    elif env_id == 'env_044_act52side' and enemy['id'] in (
            'enemy_10213_klbm', 'enemy_10213_klbm_2', 'enemy_10213_klbm_2_2',
            'enemy_10214_klgn', 'enemy_10214_klgn_2',
            'enemy_10215_klhjd', 'enemy_10215_klhjd_2', 'enemy_10215_klhjd_2_a',
            'enemy_10216_kltwhp', 'enemy_10216_kltwhp_2', 'enemy_10216_kltwhp_2_2'):
        result.update(kind='reviving', revive_ratio=1 + b['reborn_attr.max_hp'],
                      revive_delay=b['reborn.duration'])
        inactive = b.get('fireseedAbility.init_stack_cnt') == 0
        if inactive:
            result.update(initial_hp_ratio=1 + b['reborn_attr.max_hp'], revive_ratio=0)
        if enemy['id'] in ('enemy_10213_klbm', 'enemy_10213_klbm_2', 'enemy_10213_klbm_2_2'):
            result['block_cost'] = 0
        if enemy['id'] in ('enemy_10215_klhjd', 'enemy_10215_klhjd_2', 'enemy_10215_klhjd_2_a'):
            result['block_cost'] = 2
        if enemy['id'] in ('enemy_10216_kltwhp', 'enemy_10216_kltwhp_2', 'enemy_10216_kltwhp_2_2'):
            result['unknown'].append('vase:channel_stun_and_beam_suppression_not_simulated')
        result['unknown'].append('matrix_release_and_energy_field_interaction_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_10244_dctdog':
        result['unknown'].append('dctdog:death_sp_gain_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_10243_dctppr':
        result['block_cost'] = 0
        result['unknown'].append('dctppr:deathrattle_damage_and_doze_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_10245_dcttur':
        result['unknown'].append('dcttur:dropped_shell_taunt_def_drop_and_speed_gain_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_10247_dctles':
        dr = b['Passive.damage_resistance']
        _require(0 <= dr < 1, 'Unsupported dctles damage resistance')
        result.update(kind='directional_shield', damage_resistance=dr,
                      max_stacks=int(b['Passive.stack_cap']),
                      attack_per_stack=b['Passive.atk_per_stack'])
        result['unknown'].append('dctles:directional_damage_reduction_stacking_atk_and_speed_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_10248_dctapm':
        result['unknown'].append('dctapm:arrow_rain_aoe_and_doze_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_10249_dctthf':
        result['unknown'].append('dctthf:sp_steal_sleep_and_flee_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_10250_dctmst':
        result['block_cost'] = 0
        result['unknown'].append('dctmst:periodic_enemy_sleep_and_heal_aura_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_10251_dctpmg':
        summon = next((s for s in enemy.get('skills') or [] if s.get('prefabKey') == 'SummonBegin'), None)
        _require(summon is not None, 'Missing dctpmg SummonBegin skill')
        dr = blackboard(summon.get('blackboard'))['damage_resistance']
        _require(0 <= dr < 1, 'Unsupported dctpmg channel damage resistance')
        result.update(kind='channeling_summoner', damage_resistance=dr)
        result['unknown'].append('dctpmg:periodic_summon_and_channel_resistance_not_simulated')
    elif env_id == 'env_056_act56side_dreamkeeper_manager_iter2' and enemy['id'] == 'enemy_1599_dctwch':
        result.update(kind='reviving', block_cost=0, revive_ratio=1.0,
                      revive_delay=b['Reborn.duration'] + b['Reborn.disappear_duration'])
        result['unknown'].append('dctwch:phase2_extra_routes_aura_barrier_sp_drain_summons_and_doze_counter_not_simulated')
    elif enemy.get('skills') or enemy.get('talent_blackboard'):
        result.update(kind='unsupported')
        result['unknown'].append('unimplemented_enemy_skills_or_talents')
    return result


def duel(attrs, behavior, enemy, mechanics, *, horizon=60, skill_enabled=True, start_stacks=None,
         effect_rules=None, conditions=()):
    """Continuous-contact attack and delayed-effect events; no spatial admission."""
    horizon = number(horizon, 'horizon', .001)
    _require(horizon <= 600, 'Combat horizon exceeds 600 seconds')
    e = enemy['attributes']
    max_hp = number(e['maxHp'], 'enemy HP', .001)
    hp = max_hp * mechanics.get('initial_hp_ratio', 1)
    passive = behavior.get('passive', False)
    sp_data = behavior['sp']
    sp, need = number(sp_data['initSp'], 'initial SP'), number(sp_data['spCost'], 'SP cost')
    sp_kind = sp_data['spType']
    if not passive:
        _require(sp_kind in ('INCREASE_WITH_TIME', 'INCREASE_WHEN_ATTACK',
                             'INCREASE_WHEN_TAKEN_DAMAGE'), 'Unknown SP recovery type')
    sp_rate = number(attrs.get('spRecoveryPerSec', 1), 'SP recovery')
    active_until = (max(0., behavior['duration']) if behavior.get('duration', -1) > 0
                    else math.inf) if passive and skill_enabled else -1.
    now = last = next_attack = next_ready = 0.
    ammo, attacks, hits, total, revives, overloads, launches = 0, 0, 0, 0., 0, 0, 0
    pending_seq = 0
    idle_since, active_ramp_bonus, was_active, funnel_stacks = 0., 0., passive and skill_enabled, 0
    stacks = mechanics.get('initial_stacks', 0) if start_stacks is None else start_stacks
    stack_hits, stunned_until, debuffed_until, invulnerable_until = 0, -1., -1., -1.
    defense, base_resistance = e['def'], e['magicResistance']
    first_activation = kill_time = None
    activations, pending = [], []
    breakdown = {}
    effects = TargetEffects(enemy, effect_rules)

    def packet(attack, kind, *, penetration=False):
        nonlocal hp, total, hits, stacks, stack_hits, stunned_until, overloads
        nonlocal revives, next_ready, invulnerable_until, defense, base_resistance, debuffed_until, funnel_stacks
        if now < next_ready:
            return 'hidden', 0
        stack_reduction = stacks * mechanics.get('reduction_per_stack', 0) if now >= stunned_until else 0
        reduction = min(1.0, stack_reduction + mechanics.get('damage_resistance', 0))
        resistance = max(0, base_resistance + effects.resistance_add(now)) * (
            1 + behavior.get('resistance_debuff', 0) if now < debuffed_until else 1)
        def_loss = effects.defense_stacks * (effect_rules['erosion_defense_loss'] if effect_rules else 0)
        value = damage_packet(attack, kind, defense=max(0, defense - def_loss), resistance=resistance,
            elemental_resistance=e.get('epDamageResistance', 0), reduction=reduction,
            flat_penetration=behavior.get('flat_penetration', 0) if penetration else 0,
            percent_penetration=behavior.get('percent_penetration', 0) if penetration else 0)
        if now < invulnerable_until:
            value = 0
        actual = min(hp, value)
        total += actual
        breakdown[kind] = breakdown.get(kind, 0) + actual
        hp -= value
        hits += 1
        if mechanics['kind'] == 'basin' and now >= stunned_until:
            stack_hits += 1
            if stack_hits >= mechanics['hits_per_stack']:
                stack_hits = 0
                stacks += 1
                if stacks > mechanics['max_stacks']:
                    stacks = 0
                    stunned_until = now + mechanics['stun_duration']
                    overloads += 1
        if hp <= 0 and mechanics.get('revive_ratio', 0) and not revives:
            hp = max_hp * mechanics['revive_ratio']
            revives += 1
            next_ready = now + mechanics['revive_delay']
            invulnerable_until = next_ready + mechanics.get('revive_invulnerability', 0)
            defense = max(0, defense + mechanics.get('revive_defense_add', 0))
            base_resistance = max(0, base_resistance + mechanics.get('revive_resistance_add', 0))
            stacks = mechanics.get('revive_stacks', stacks)
            debuffed_until = -1.
            funnel_stacks = 0
            effects.reborn(now)
            return 'reborn', actual
        return ('dead' if hp <= 0 else 'alive'), actual

    def trigger_necrosis(amount):
        nonlocal pending_seq
        if amount <= 0:
            return
        if effects.feed_necrosis(amount, now):
            interval_n = effect_rules['necrosis_interval']
            ticks = max(1, int(round(effect_rules['necrosis_duration'] / interval_n)))
            for tick in range(1, ticks + 1):
                pending_seq += 1
                due = now + tick * interval_n
                heapq.heappush(pending, (due, pending_seq, 'elemental',
                                         effect_rules['necrosis_damage'], revives))

    def apply_controls(trigger):
        for spec in behavior.get('control_events', []):
            if spec['trigger'] != trigger:
                continue
            if effect_rules is None:
                effects.unknown.add('control:pinned_effect_rules_missing')
                continue
            condition = spec.get('condition')
            if condition == 'flying_target_in_range':
                accepted = flying
            elif condition == 'ground_target':
                accepted = not flying
            else:
                accepted = condition is None or condition in conditions
            if not accepted:
                if condition not in ('flying_target_in_range', 'ground_target'):
                    effects.unknown.add('control:condition_not_assumed:' + str(condition))
                continue
            duration = min(horizon - now, active_until - now) if spec['duration'] == 'skill' else spec['duration']
            ratio = effect_rules['sluggish_ratio'] if spec.get('ratio') == 'sluggish' else spec.get('ratio')
            if effects.apply(spec['kind'], now, duration, ratio=ratio) and spec['duration'] == 'skill':
                effects.statuses[-1]['bound_to_skill'] = True

    flying = enemy.get('motion', enemy.get('data', {}).get('motion')) == 'FLY'
    effective_skill = skill_enabled and (not flying or behavior.get('air_target_skill', False))
    can_ever_hit = (not flying) or behavior.get('air_target_normal', False) or effective_skill

    while can_ever_hit and attacks < 100000:
        next_attack = max(next_attack, next_ready)
        # Delayed damage precedes an ordinary attack at the same timestamp.
        delayed = bool(pending and pending[0][0] <= next_attack)
        now = pending[0][0] if delayed else next_attack
        if now >= horizon:
            break
        if delayed:
            _, _, kind, value, life_gen = heapq.heappop(pending)
            if life_gen is not None and life_gen != revives:
                continue
            outcome, _ = packet(value, kind)
            if outcome == 'dead':
                kill_time = now
                break
            continue
        active = active_until > now
        if was_active and not active:
            idle_since = active_until if math.isfinite(active_until) else now
            active_ramp_bonus = 0.
            was_active = False
        if sp_kind == 'INCREASE_WITH_TIME':
            free_time = max(0., now - max(last, active_until)) if active_until > last else now - last
            sp = min(need * sp_data.get('maxChargeTime', 1), sp + free_time * sp_rate)
        skip_burst = behavior.get('necrosis_skip_during_burst', False) and effects.necrosis_active(now)
        if effective_skill and not active and not skip_burst and sp >= need and need > 0:
            sp -= need
            first_activation = now if first_activation is None else first_activation
            activations.append(now)
            tr = behavior.get('trait_ramp')
            if tr:
                idle = max(0., now - idle_since)
                active_ramp_bonus = min(1., idle / tr['ramp_seconds']) * tr['max_atk_up'] * tr['skill_multiplier']
            else:
                active_ramp_bonus = 0.
            mode = behavior['mode']
            perm_at = behavior.get('permanent_after_activations', 0)
            if (perm_at and len(activations) >= perm_at) or mode in ('permanent', 'ammo'):
                active_until = math.inf
                ammo = behavior.get('ammo', 0) if mode == 'ammo' else 0
            elif mode in ('next_attack', 'conditional_heal'):
                active_until = now + .00001
            else:
                active_until = now + max(0, behavior['duration'])
            active = True
            was_active = True
            apply_controls('skill')
        last = now
        attacks += 1
        can_hit = (behavior.get('air_target_skill', False) if active
                   else behavior.get('air_target_normal', False)) if flying else True
        kind = behavior['damage_type'] if active else behavior.get('damage_type_normal', behavior['damage_type'])
        if (behavior['mode'] == 'cost' and active
                or (not active and behavior.get('normal_attack', True) is False)
                or not can_hit
                or kind == 'healing'):
            next_attack = now + attack_interval(attrs['baseAttackTime'], attrs['attackSpeed'])
            continue
        second_up = behavior.get('second_use_attack_up', 0) if (active and len(activations) >= 2) else 0
        attack = attrs['atk'] * (1 + (behavior['attack_up'] + second_up + active_ramp_bonus if active else 0))
        if active and behavior.get('skill_only_aura', False):
            trigger_necrosis(attack * behavior.get('necrosis_atk_ratio', 0))
            if now >= invulnerable_until:
                apply_controls('hit')
            interval = skill_attack_interval(attrs['baseAttackTime'], attrs['attackSpeed'], behavior)
            next_attack = max(now + interval, next_ready)
            continue
        fr = behavior.get('funnel_ramp')
        if fr:
            scale_now = min(fr['max'], fr['init'] + funnel_stacks * fr['delta'])
            packets = [scale_now] * (behavior['hits'] if active else 1)
            funnel_stacks += 1
        else:
            multiplier = behavior['attack_scale'] if active else 1
            packets = behavior.get('packets_skill' if active else 'packets_normal')
            packets = packets if packets is not None else [multiplier] * (behavior['hits'] if active else 1)
        if active and behavior.get('resistance_debuff'):
            debuffed_until = now + behavior['debuff_duration']
        outcome = 'alive'
        for item in packets:
            scale, packet_kind = item if isinstance(item, tuple) else (item, kind)
            outcome, actual = packet(attack * scale, packet_kind, penetration=True)
            if outcome != 'alive':
                break
            if active and effects.feed_erosion(actual * behavior.get('erosion_ratio', 0), now):
                outcome, _ = packet(effect_rules['erosion_damage'], 'elemental')
                if outcome != 'alive':
                    break
                rocket = behavior.get('erosion_rocket')
                if rocket and active_until > now and ammo > 0 and enemy.get('motion', enemy.get('data', {}).get('motion')) == 'WALK':
                    ammo -= 1
                    launches += 1
                    # Fixed-target/tile contact scenario. Each physical and
                    # elemental packet resolves separately with live defenses.
                    for tick in range(1, rocket['ticks'] + 1):
                        for damage_kind, raw in (('physical', attrs['atk'] * rocket['physical_scale']),
                                                  ('elemental', attrs['atk'] * rocket['elemental_scale'])):
                            due = now + tick * rocket['interval']
                            if due <= now + rocket['lifetime']:
                                pending_seq += 1
                                heapq.heappush(pending, (due, pending_seq, damage_kind, raw, None))
                    if ammo <= 0:
                        active_until = now
            if active and behavior.get('necrosis_ratio'):
                trigger_necrosis(actual * behavior['necrosis_ratio'])
            if active and behavior.get('necrosis_atk_ratio'):
                trigger_necrosis(attack * behavior['necrosis_atk_ratio'])
            elif not active and behavior.get('necrosis_atk_ratio_normal'):
                trigger_necrosis(attack * behavior['necrosis_atk_ratio_normal'])
        if outcome == 'alive' and behavior.get('bonus_arts_from_enemy_def'):
            live_def = max(0, defense - effects.defense_stacks * (effect_rules['erosion_defense_loss'] if effect_rules else 0))
            outcome, _ = packet(live_def * behavior['bonus_arts_from_enemy_def'], 'arts', penetration=True)
        if hp <= 0:
            kill_time = now
            break
        if active and outcome == 'alive' and now >= invulnerable_until:
            apply_controls('hit')
        if sp_kind == 'INCREASE_WHEN_ATTACK' and not active:
            sp += 1
        if active and behavior['mode'] == 'ammo' and behavior.get('ammo_trigger') != 'erosion':
            ammo -= behavior.get('ammo_per_attack', 1)
            if ammo <= 0:
                active_until = now
                for state in effects.statuses:
                    if state.get('bound_to_skill') and state['end'] > now:
                        state['end'] = now
        elif active and behavior['mode'] in ('next_attack', 'conditional_heal'):
            active_until = now
        interval = (skill_attack_interval(attrs['baseAttackTime'], attrs['attackSpeed'], behavior)
                    if active else attack_interval(attrs['baseAttackTime'], attrs['attackSpeed']))
        next_attack = max(now + interval, next_ready)
    return {'damage': round(total, 3), 'kill_time': kill_time, 'damage_instances': hits,
            'damage_by_type': {k: round(v, 3) for k, v in breakdown.items()},
            'attack_events': attacks, 'skill_activations': activations,
            'average_dps_over_horizon': round(total / horizon, 3),
            'first_skill_activation': first_activation, 'revives': revives, 'overloads': overloads,
            'remaining_hp': round(max(0, hp), 3), 'final_stacks': stacks,
            'remaining_ammo': ammo, 'bombardments_launched': launches,
            'effects': effects.report(kill_time if kill_time is not None else horizon),
            'scenario': 'continuous_single_target_contact_from_deployment',
            'timing': 'attack_cadence_estimate_without_animation_or_SP_tick_quantization'}


def route_segments(route):
    """Keep teleport discontinuities; never create attack coverage through the gap."""
    segments, points, visible, wait = [], [route['start']], True, 0.
    unknown = []
    for cp in route['checkpoints']:
        kind = cp['type']
        if kind == 'MOVE' and visible:
            points.append(cp['position'])
        elif kind == 'DISAPPEAR' and visible:
            segments.append(points)
            points, visible = [], False
        elif kind == 'APPEAR_AT_POS' and not visible:
            points, visible = [cp['position']], True
        elif kind == 'WAIT_FOR_SECONDS':
            wait += cp['time']
        else:
            unknown.append(kind)
    if visible:
        points.append(route['end'])
        segments.append(points)
    return {'segments': segments, 'wait_seconds': wait, 'unsupported': unknown}


def rotation_estimate(attrs, behavior, enemy, mechanics, *, horizon=120, skill_enabled=True, effect_rules=None):
    """Sustained single-target scenario with the enemy's defenses and state rules.

    Artificial durability avoids stopping at the first kill. This does not alter
    the source enemy or claim that a moving enemy stays in range for the horizon.
    Revival/inactive HP transitions are intentionally reserved for the real-HP
    duel; the rotation scenario measures attack/SP cadence against one life.
    """
    target = copy.deepcopy(enemy)
    target['attributes']['maxHp'] = 1e15
    state = dict(mechanics, revive_ratio=0, initial_hp_ratio=1)
    result = duel(attrs, behavior, target, state, horizon=horizon, skill_enabled=skill_enabled,
                  effect_rules=effect_rules)
    return {'scenario': 'sustained_contact_with_enemy_defences_and_artificial_durability',
            'horizon_seconds': horizon, 'damage': result['damage'],
            'average_dps': result['average_dps_over_horizon'],
            'attack_events': result['attack_events'], 'damage_instances': result['damage_instances'],
            'skill_activations': result['skill_activations'], 'overloads': result['overloads'],
            'damage_by_type': result['damage_by_type'], 'effects': result['effects'],
            'bombardments_launched': result['bombardments_launched'], 'remaining_ammo': result['remaining_ammo']}


def blocking_queue(capacity, arrivals):
    """A stated arrival/service scenario, including multi-slot and unblockable enemies."""
    _require(type(capacity) is int and capacity >= 0, 'Invalid blocking capacity')
    releases, used, peak, leaks = [], 0, 0, []
    for index, arrival in enumerate(sorted(arrivals, key=lambda a: a['time'])):
        at = number(arrival['time'], 'arrival time')
        cost = arrival['block_cost']
        _require(type(cost) is int and cost >= 0, 'Invalid enemy block cost')
        service = number(arrival['service_seconds'], 'kill service time')
        while releases and releases[0][0] <= at:
            _, released = heapq.heappop(releases)
            used -= released
        if cost == 0 or used + cost > capacity:
            leaks.append({'index': index, 'time': at, 'block_cost': cost})
        else:
            used += cost
            peak = max(peak, used)
            heapq.heappush(releases, (at + service, cost))
    return {'peak_occupied_slots': peak, 'overflow': leaks,
            'assumption': 'independent_service_times_without_shared_attack_or_survival'}


def evaluate_plan(graph, content, box, catalog, chars, skills, ranges, *, horizon=60,
                  equipment=None, equip_metadata=None, effect_rules=None):
    _require(graph.get('stage', {}).get('difficulty') == 'NORMAL',
             'Challenge combat evaluation is unsupported: difficulty runes are not simulated.')
    _, _, tiles = _map(graph)
    try:
        env = active_environment(graph)
    except BattleSolverError:
        env = None
    rows = []
    paths = {}
    for route in graph['routes']:
        trace = route_segments(route)
        cells = set()
        if not trace['unsupported'] and route['motion_mode'] in ('WALK', 'FLY'):
            expand = _fly_line if route['motion_mode'] == 'FLY' else _shortest
            try:
                for segment in trace['segments']:
                    cells.update(tuple(p) for p in segment)
                    for first, second in zip(segment, segment[1:]):
                        cells.update(expand(tuple(first), tuple(second), tiles))
                cells.discard(tuple(route['end']))
                paths[route['index']] = cells
            except BattleSolverError:
                pass
    placements = {a['name']: a for a in content['actions'] if a.get('type') == 'Deploy'}
    for spec in content['opers']:
        identity = catalog.resolve(spec['name'])
        _require(identity is not None and identity.id in box.operators, 'Missing combat operator identity')
        progress, char = box.operators[identity.id], chars[identity.id]
        bounds, unknown = operator_attributes(char, progress)
        sid = identity.skills.get(spec['skill'])
        mastery = (progress.skills or {}).get(sid)
        _require(progress.main_skill_level is not None and mastery is not None and mastery.mastery is not None,
                 'Unknown combat skill training')
        level_number = progress.main_skill_level + mastery.mastery
        _require(sid in skills and 1 <= level_number <= len(skills[sid]['levels']), 'Skill source missing level')
        behavior = skill_behavior(sid, skills[sid]['levels'][level_number - 1], char)
        module = {'attributes': {}, 'talents': {}, 'trait': {}, 'unknown': []}
        if equipment is not None and equip_metadata is not None:
            module = equipment_effects(identity.id, spec, identity, progress, equipment, equip_metadata)
            mapping = {'atk': 'atk', 'def': 'def', 'max_hp': 'maxHp', 'attack_speed': 'attackSpeed', 'cost': 'cost'}
            for key, value in module['attributes'].items():
                if key in mapping:
                    if key == 'cost':
                        bounds[mapping[key]] = [max(0., v + value) for v in bounds[mapping[key]]]
                    else:
                        bounds[mapping[key]] = [v + value for v in bounds[mapping[key]]]
                else:
                    unknown.append('equipment:attribute:' + key)
            unknown.extend(module['unknown'])
        elif spec.get('requirements', {}).get('module', 0) or progress.default_equip_id:
            unknown.append('equipment:combat_source_not_supplied')
        talents = operator_talents(char, progress, module)
        if behavior is not None:
            trait = module['trait']
            behavior['flat_penetration'] = (trait.get('magic_resist_penetrate_fixed', 0)
                                            if behavior['damage_type'] == 'arts' else 0) + behavior[
                                                'flat_penetration']
            if trait.get('attack_speed'):
                bounds['attackSpeed'] = [v + trait['attack_speed'] for v in bounds['attackSpeed']]
            if sid == 'skchr_wisdel_3' and talents:
                t = talents[0]
                count = 2 if trait.get('attack@enable_third_attack') == 1 else 1
                aftershock = trait.get('attack@append_atk_scale', .5)
                behavior['packets_normal'] = [t['attack@main_atk_scale']] + [aftershock] * count
                behavior['packets_skill'] = [behavior['attack_scale'] * s for s in behavior['packets_normal']]
                behavior['unknown'].append('wisadel:aftershock_delays_and_mark_explosions_not_simulated')
            elif sid in ('skchr_amgoat_2', 'skchr_amgoat_3') and talents:
                # This self-applicable caster talent shares the attack additive modifier zone.
                bonus = talents[0].get('atk', 0)
                behavior['attack_up'] += bonus
                for key in ('atk',):
                    bounds[key] = [v * (1 + bonus) for v in bounds[key]]
                # The active modifier must not apply the talent twice.
                behavior['attack_up'] = (1 + behavior['attack_up']) / (1 + bonus) - 1
            elif sid == 'skchr_cerber_2' and talents:
                behavior['bonus_arts_from_enemy_def'] = talents[0].get('atk_scale', 0)
            elif sid == 'skchr_gdglow_3' and len(talents) >= 2:
                behavior['flat_penetration'] += talents[1].get('magic_resist_penetrate_fixed', 0)
            elif sid == 'skchr_cello_3' and talents:
                base_rate = talents[0].get('ep_damage_ratio', behavior['necrosis_atk_ratio'])
                amp = talents[1].get('ep_damage_scale', 1.) if len(talents) >= 2 else 1.
                delta = behavior.get('necrosis_aura_scale_delta', 1.)
                behavior['necrosis_atk_ratio'] = base_rate * (1. + (amp - 1.) * delta)
                behavior['necrosis_atk_ratio_normal'] = base_rate * amp
        place = placements.get(spec['name'])
        _require(place is not None, 'Combat evaluation needs a fixed deployment')
        tile = tiles[tuple(place['location'])]
        if char.get('talents'):
            unknown.append('talents:effects_and_rng_not_simulated')
        entry = {'name': spec['name'], 'skill_id': sid, 'skill_level': level_number,
                 'attributes': bounds, 'location': place['location'], 'tile': tile['tile_key'],
                 'unknown': unknown, 'matchups': []}
        entry['equipment'] = module
        if behavior is None:
            entry.update(status='unsupported_skill')
            rows.append(entry)
            continue
        entry.update(status='conditional_estimate', behavior=behavior)
        unknown.extend(behavior['unknown'])
        base = {k: v[0] for k, v in bounds.items()}
        if env and env.get('sp_recovery_add'):
            base['spRecoveryPerSec'] = max(0.0, base['spRecoveryPerSec'] + env['sp_recovery_add'])
            unknown.append(f"env:{env['id']}:sp_depletion_applied_without_field_or_aura_simulation")
        if tile['tile_key'] == 'tile_infection':
            effects = blackboard(tile['raw'].get('blackboard'))
            base['atk'] *= 1 + effects['atk']
            base['attackSpeed'] += effects['attack_speed']
            unknown.append('infection:self_damage_duration_and_healing_need_not_simulated')
        elif tile['tile_key'] in ('tile_act56side_dream_road', 'tile_act56side_dream_wall'):
            effects = blackboard(tile['raw'].get('blackboard'))
            base['spRecoveryPerSec'] = max(0.0, base['spRecoveryPerSec'] + effects.get('sp_recovery_per_sec', 0.0))
            unknown.append('dream_tile:periodic_sp_and_doze_extension_not_simulated')
        elif tile['tile_key'] not in ('tile_floor', 'tile_wall', 'tile_road'):
            unknown.append('placement_tile_effect:' + tile['tile_key'])
        range_id = char['phases'][progress.elite]['rangeId']
        _require(range_id in ranges, 'Missing authoritative normal attack range')
        # Game range offsets use right/up axes; normalize dy into graph's down axis.
        footprint = {tuple((place['location'][0] + dx, place['location'][1] + dy))
            for cell in ranges[range_id]['grids'] for dx, dy in [
                _rotate([cell['col'], -cell['row']], place['direction'])]}
        entry['range_tiles'] = [list(p) for p in sorted(footprint)]
        skill_range_id = skills[sid]['levels'][level_number - 1].get('rangeId') or range_id
        _require(skill_range_id in ranges, 'Missing authoritative skill attack range')
        if behavior.get('global_skill_range'):
            skill_footprint = set(tiles)
        else:
            skill_grids = list(ranges[skill_range_id]['grids'])
            extend = behavior.get('range_forward_extend', 0)
            if extend > 0 and skill_grids:
                max_col = max(cell['col'] for cell in skill_grids)
                front_rows = sorted({cell['row'] for cell in skill_grids if cell['col'] == max_col})
                for step in range(1, extend + 1):
                    for row in front_rows:
                        skill_grids.append({'row': row, 'col': max_col + step})
            skill_footprint = {tuple((place['location'][0] + dx, place['location'][1] + dy))
                for cell in skill_grids for dx, dy in [
                    _rotate([cell['col'], -cell['row']], place['direction'])]}
        entry['skill_range_tiles'] = [list(p) for p in sorted(skill_footprint)]
        entry['covered_routes_skill'] = sorted(i for i, path in paths.items() if path & skill_footprint)
        entry['covered_routes'] = sorted(i for i, path in paths.items() if path & footprint)
        entry['intercepted_routes'] = sorted(i for i, path in paths.items() if tuple(place['location']) in path)
        entry['block_count_normal'] = base['blockCnt']
        entry['block_count_skill'] = max(0, base['blockCnt'] + behavior['block_add'])
        entry['attack_interval_normal'] = attack_interval(base['baseAttackTime'], base['attackSpeed'])
        entry['attack_interval_skill'] = skill_attack_interval(base['baseAttackTime'], base['attackSpeed'], behavior)
        entry['self_heal_per_second_skill'] = max(
            base['maxHp'] * behavior['self_heal_ratio'],
            behavior.get('self_heal_per_hit', 0) / entry['attack_interval_skill'])
        if behavior['damage_type'] == 'healing' or behavior.get('damage_type_normal') == 'healing':
            if behavior.get('healing_per_sec_ratio'):
                entry['healing_per_second_skill_per_target'] = base['atk'] * behavior['healing_per_sec_ratio']
            else:
                heal_scale = (behavior['heal_scale_skill']
                              if behavior.get('heal_scale_skill') is not None else behavior['attack_scale'])
                heal_atk_up = behavior['attack_up'] + behavior.get('second_use_attack_up', 0)
                entry['healing_per_second_skill_per_target'] = (
                    base['atk'] * (1 + heal_atk_up) * heal_scale / entry['attack_interval_skill'])
            entry['healing_target_limit_skill'] = behavior.get('heal_targets', behavior['targets'])
        entry['first_charge_seconds'] = ((behavior['sp']['spCost'] - behavior['sp']['initSp']) /
            base['spRecoveryPerSec'] if behavior['sp']['spType'] == 'INCREASE_WITH_TIME'
            and base['spRecoveryPerSec'] > 0 else None)
        entry['conditional_control_scenarios'] = []
        for event_spec in behavior.get('control_events', []):
            if not event_spec.get('condition') or event_spec['condition'] in ('flying_target_in_range', 'ground_target'):
                continue
            for enemy in graph['enemies'].values():
                state = TargetEffects(enemy, effect_rules)
                if effect_rules is None:
                    state.unknown.add('control:pinned_effect_rules_missing')
                else:
                    duration = horizon if isinstance(event_spec['duration'], str) else event_spec['duration']
                    ratio = (effect_rules['sluggish_ratio']
                             if event_spec.get('ratio') == 'sluggish' else event_spec.get('ratio'))
                    state.apply(event_spec['kind'], 0, duration, ratio=ratio)
                scenario = {'enemy_id': enemy['id'], 'condition': event_spec['condition'],
                    'assumption': 'one qualifying trigger at scenario start; contact duration is hypothetical',
                    'credited_to_primary_estimate': False, 'effects': state.report(horizon)}
                if event_spec['condition'] == 'target_in_vortex':
                    vortex = behavior['vortex']
                    scenario['while_in_vortex'] = {
                        'erosion_per_second_before_resistance': vortex['erosion_per_second'],
                        'physical_damage_per_tick_before_enemy_mechanics': damage_packet(base['atk'] * vortex[
                            'physical_scale_per_second'], 'physical', defense=enemy['attributes']['def'])}
                entry['conditional_control_scenarios'].append(scenario)
        if behavior['damage_type'] != 'healing':
            for enemy in graph['enemies'].values():
                mechanics = enemy_behavior(enemy, graph)
                matchup = {'enemy_id': enemy['id'], 'enemy': enemy['name'], 'mechanics': mechanics}
                if mechanics['kind'] == 'unsupported':
                    matchup['status'] = 'unsupported_enemy_mechanics'
                else:
                    matchup['status'] = 'conditional_estimate'
                    skill_enabled = behavior['automatic'] or spec.get('skill_usage', 0) != 0 or any(
                        a.get('type') == 'Skill' and a.get('name') == spec['name'] for a in content['actions'])
                    matchup['duel'] = duel(base, behavior, enemy, mechanics, horizon=horizon,
                        skill_enabled=skill_enabled, effect_rules=effect_rules)
                    matchup['rotation'] = rotation_estimate(base, behavior, enemy, mechanics,
                        horizon=horizon, skill_enabled=skill_enabled, effect_rules=effect_rules)
                    if mechanics['kind'] == 'matrix':
                        # One ordinary attack, without a passive deployment buff
                        # or active skill. Search combines this with finite path
                        # contact; it must not credit an early buff forever.
                        interval = entry['attack_interval_normal']
                        normal = duel(base, behavior, enemy, mechanics, horizon=interval,
                                      skill_enabled=False, effect_rules=effect_rules)
                        matchup['normal_attack_damage'] = normal['damage']
                    unknown.extend(enemy['id'] + ':' + item for item in
                                   matchup['duel']['effects']['unknown'])
                    if mechanics['kind'] == 'basin':
                        # A second explicit scenario exposes sensitivity to external matrix feeding.
                        matchup['max_stacks_duel'] = duel(base, behavior, enemy, mechanics, horizon=horizon,
                            skill_enabled=behavior['automatic'] or spec.get('skill_usage', 0) != 0,
                            start_stacks=mechanics['max_stacks'], effect_rules=effect_rules)
                    if mechanics.get('max_stacks') and mechanics.get('attack_per_stack'):
                        enemy_atk = enemy['attributes']['atk'] + mechanics['max_stacks'] * mechanics['attack_per_stack']
                        matchup['max_stacks_incoming_physical_dps'] = damage_packet(enemy_atk, 'physical',
                            defense=base['def'] * (1 + behavior['defense_up'])) / attack_interval(
                                enemy['attributes']['baseAttackTime'], enemy['attributes']['attackSpeed'])
                entry['matchups'].append(matchup)
            by_enemy = {m['enemy_id']: m for m in entry['matchups']}
            pressure = {}
            for spawn in graph['spawns']:
                if spawn['route_index'] not in entry['intercepted_routes']:
                    continue
                key = f"{spawn['wave']}:{spawn['fragment']}"
                item = pressure.setdefault(key, {'arrivals': [], 'unknown': []})
                service = by_enemy[spawn['enemy_id']].get('duel', {}).get('kill_time')
                if service is None:
                    item['unknown'].append(spawn['enemy_id'] + ':no_kill_within_horizon')
                    continue
                _require(spawn['count'] <= 5000, 'Blocking scenario spawn count too large')
                item['arrivals'].extend({'time': spawn['pre_delay'] + i * spawn['interval'],
                    'block_cost': by_enemy[spawn['enemy_id']]['mechanics'].get('block_cost', 1),
                    'service_seconds': service} for i in range(spawn['count']))
            entry['blocking_scenarios'] = {key: {
                'normal_capacity': blocking_queue(int(entry['block_count_normal']), item['arrivals']),
                'skill_capacity': blocking_queue(int(entry['block_count_skill']), item['arrivals']),
                'unknown': item['unknown'],
                'assumptions': ['Independent fragment-relative arrivals; no fabricated global spawn timeline.',
                                'Ordinary one-slot enemies; actual travel, stun, immunity and shared DPS are not included.']}
                for key, item in pressure.items()}
        rows.append(entry)
    return {'schema': 1, 'model_version': MODEL_VERSION, 'proof_status': 'unproven',
            'graph_sha256': sha256_bytes(canonical_json(graph)),
            'copilot_sha256': sha256_bytes(canonical_json(content)), 'horizon_seconds': horizon,
            'operators': rows, 'routes': {str(r['index']): route_segments(r) for r in graph['routes']},
            'map_unknown': graph['mechanics']['unknown'],
            'limitations': ['No full-map scheduler, target selection, blocking queue or survival simulation.',
                'Numbers describe the stated single-target scenario, not guaranteed live damage or victory.',
                'Unmodeled talents, modules, summons, fields and RNG remain explicit; do not use estimates as admission.',
                'Live admission requires three fresh identical practice three-stars independently of this report.']}
