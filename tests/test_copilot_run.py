import copy
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from maa_planner.copilot_core import terminal_result, map_recognized, home_recognized, launch_game
from maa_planner.copilot_matcher import OperatorCatalog, OperatorIdentity, match_candidate
from maa_planner.copilot_run import (bind_formation, device, device_lock, execute, experiment, load_policy,
                                     select_candidate, full_candidate, ExperimentError, main, failure_message, ACCOUNT_NOTICE)
from maa_planner.copilot_run import semiautomatic_title, filter_candidates
from maa_planner.copilot_static import build_catalog
from maa_planner.operator_box import Operator, OperatorBox
from maa_planner.prts import CopilotCandidate, StageCatalog, PrtsCopilotClient
from tests.test_prts import Opener, page, row


def candidate(id=1, names=('A',)):
    return CopilotCandidate(id, 'stage', 'test',
                            [{'name': n, 'skill': 1, 'role': None, 'requirements': {}} for n in names], [], None, {})


def events():
    def e(msg, **kw):
        return {'message': msg, 'details': dict(uuid='device', taskid=7, taskchain='Copilot', **kw)}
    return [e(10001), e(20003, what='CopilotListLoadTaskFileSuccess',
                       details={'stage_name': 'stage', 'file_name': '/run/execution.json'}),
            e(20002, subtask='BattleFormationTask'), e(20002, subtask='BattleProcessTask'),
            e(10002), {'message': 3, 'details': {'finished_tasks': [6, 7]}}]


def raid_confirmation():
    return {'message': 20002, 'details': {
        'uuid': 'device', 'taskid': 7, 'taskchain': 'Copilot', 'subtask': 'ProcessTask',
        'details': {'task': 'RaidConfirm', 'algorithm': 'MatchTemplate', 'action': 'DoNothing',
                    'result': {'template': 'NormalDifficulty.png', 'score': 0.98}}}}


def result(records):
    return terminal_result(records, task_id=7, stage='stage', filename='/run/execution.json')


class CopilotRunTests(unittest.TestCase):
    def test_candidate_selection_only_narrows_the_validated_query(self):
        options = [candidate(1), candidate(2), candidate(3)]
        retained, excluded = filter_candidates(options, excluded_ids={1})
        self.assertEqual([c.id for c in retained], [2, 3])
        self.assertEqual(excluded, [{'copilot_id': 1, 'reason': 'user_excluded'}])
        retained, excluded = filter_candidates(options, copilot_id=2)
        self.assertEqual([c.id for c in retained], [2])
        self.assertEqual(len(excluded), 2)
        with self.assertRaises(ExperimentError):
            filter_candidates(options, copilot_id=4)
        options[1] = replace(options[1], title='【半自动】test')
        retained, excluded = filter_candidates(options, copilot_id=2)
        self.assertEqual(retained, [])
        self.assertIn({'copilot_id': 2, 'reason': 'semiautomatic_title'}, excluded)

    def test_candidate_selection_rejects_conflicts_before_device_or_query(self):
        for selected, excluded in ((1, [1]), (0, []), (None, [-1]), (True, [])):
            with patch('maa_planner.copilot_run.load_policy', return_value={}), \
                    patch('maa_planner.copilot_run.device') as device, redirect_stderr(io.StringIO()):
                with self.assertRaises(ExperimentError):
                    experiment(Path('/fixture'), 'DV-EX-5', None,
                               copilot_id=selected, exclude_copilot_ids=excluded)
                device.assert_not_called()

    def test_semiautomatic_tags_do_not_infer_requirements_from_prose(self):
        for title in ('【自用/半自动/改良】关卡', '半自动', '[半自动] test', '（半自动） test'):
            self.assertTrue(semiautomatic_title(title))
        for title in ('全自动', '不需要半自动操作', '自动作业（支持手动调整）'):
            self.assertFalse(semiautomatic_title(title))

    def test_skillless_static_identity_normalizes_only_the_execution_copy(self):
        catalog = build_catalog({'char_a': {'name': 'A', 'skills': []}},
                                {'charEquip': {}, 'equipDict': {}},
                                {'chars': {'char_a': {'name': 'A'}}})
        self.assertTrue(catalog.resolve('A').has_no_skills)
        box = OperatorBox('fixture', 'now', 'private',
                          {'char_a': Operator('char_a', 0, 30, 6, None, {}, {})})
        choice = candidate()
        selected = match_candidate(box, choice, catalog)
        self.assertEqual(selected.status, 'exact')
        source = {'opers': copy.deepcopy(choice.operators), 'actions': []}
        bound = bind_formation(source, selected, catalog)
        self.assertEqual(bound['opers'][0]['skill'], 0)
        self.assertEqual(source['opers'][0]['skill'], 1)

    def test_unsuccessful_stars_fail_even_after_complete_core_terminal(self):
        for stars in (0, 2):
            with self.subTest(stars=stars):
                records = events()
                observation = {'message': 20002, 'details': {
                    'uuid': 'device', 'taskid': 7, 'taskchain': 'Copilot', 'subtask': 'ProcessTask',
                    'first': ['Copilot@WaitUntilEndOfAction'], 'details': {
                        'task': f'StageDrops-Stars-{stars}', 'algorithm': 'MatchTemplate', 'action': 'DoNothing',
                        'result': {'template': f'StageDrops-Stars-{stars}.png', 'score': 0.99}}}}
                records.insert(-2, observation)
                outcome = result(records)
                self.assertEqual(outcome['status'], 'failed')
                self.assertIn('non_three_star_result', outcome['errors'])

    def test_device_waits_for_android_boot_after_adb_connects(self):
        boots = iter(['', '1'])
        def command(args):
            if args == ['waydroid', 'status']:
                return 'Session: RUNNING\nIP address: 192.168.1.2'
            if args == ['adb', 'devices']:
                return '192.168.1.2:5555 device'
            if 'getprop' in args:
                return next(boots)
            if 'pm' in args:
                return 'package:/data/app/game.apk'
            return 'Override size: 1280x720'
        with tempfile.TemporaryDirectory() as tmp, \
                patch('maa_planner.copilot_run.command', side_effect=command), \
                patch('maa_planner.copilot_run.subprocess.run'), \
                patch('maa_planner.copilot_run.time.sleep') as sleep:
            with device(Path(tmp), Path(tmp)) as address:
                self.assertEqual(address, '192.168.1.2:5555')
            sleep.assert_called_once_with(1)

    def test_android_launch_requires_explicit_success_even_with_zero_exit(self):
        for output, accepted in [('Status: ok\nComplete\n', True),
                                 ('Starting: Intent {}\nError type 3\n', False),
                                 ('Status: timeout\nComplete\n', False),
                                 ('Status: ok\n', False)]:
            with patch('maa_planner.copilot_core.subprocess.run',
                       return_value=subprocess.CompletedProcess([], 0, output)) as run:
                if accepted:
                    launch_game('device:5555')
                else:
                    with self.assertRaises(RuntimeError):
                        launch_game('device:5555')
                self.assertIn('-W', run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs['timeout'], 60)
        with patch('maa_planner.copilot_core.subprocess.run',
                   side_effect=subprocess.TimeoutExpired('adb', 60)):
            with self.assertRaises(subprocess.TimeoutExpired):
                launch_game('device:5555')

    def test_home_requires_template_evidence_not_startup_completion(self):
        event = {'taskchain': 'Custom', 'subtask': 'ProcessTask',
                 'details': {'task': 'Home', 'action': 'Stop', 'algorithm': 'MatchTemplate',
                             'result': {'template': 'SwitchTheme@ToggleSettingsMenu.png'}}}
        self.assertTrue(home_recognized(20001, event))
        self.assertFalse(home_recognized(10002, event))
        for key, value in [('task', 'ReturnButton'), ('algorithm', 'JustReturn'), ('result', {})]:
            changed = copy.deepcopy(event)
            changed['details'][key] = value
            self.assertFalse(home_recognized(20001, changed))

    def test_archive_scan_completion_does_not_prove_map(self):
        event = {'taskchain': 'Custom', 'subtask': 'ProcessTask',
                 'details': {'task': 'ZootdStageConfirmed', 'algorithm': 'OcrDetect', 'action': 'DoNothing',
                             'result': {'text': 'NL-8'}}}
        self.assertTrue(map_recognized(20002, event, 'NL-8'))
        self.assertFalse(map_recognized(10002, event, 'NL-8'))
        self.assertFalse(map_recognized(20001, event, 'NL-8'))
        for task, text in [('ZootdCopilotScan', 'NL-8'), ('ZootdStageConfirmed', '默认进度')]:
            changed = copy.deepcopy(event)
            changed['details']['task'] = task
            changed['details']['result']['text'] = text
            self.assertFalse(map_recognized(20002, changed, 'NL-8'))

    def setUp(self):
        self.catalog = OperatorCatalog([OperatorIdentity(n, n, {1: 's' + n}) for n in ('A', 'B', 'C')])
        self.box = OperatorBox('fixture', 'now', 'private',
                               {'A': Operator('A', 2, 90, 6, 7, None, None)})

    def test_policies_exact_preferred_even_when_support_allowed(self):
        options = [candidate(1, ('B',)), candidate(2)]
        for support in (False, True):
            self.assertEqual(select_candidate(self.box, options, self.catalog, support)[0].copilot_id, 2)

    def test_support_policy_and_unknown_are_enforced(self):
        self.assertIsNone(select_candidate(self.box, [candidate(1, ('B',))], self.catalog, False)[0])
        self.assertEqual(select_candidate(self.box, [candidate(1, ('B',))], self.catalog, True)[0].support_operator, 'B')
        for support in (False, True):
            self.assertIsNone(select_candidate(self.box, [candidate(1, ('unknown',))], self.catalog, support)[0])
            self.assertIsNone(select_candidate(self.box, [candidate(1, ('B', 'C'))], self.catalog, support)[0])

    def test_profiles(self):
        root = Path(__file__).resolve().parents[1]
        self.assertFalse(load_policy(root, None)['allow_support'])
        self.assertTrue(load_policy(root, 'allow-support')['allow_support'])

    def test_local_profile_override_is_not_a_navigation_whitelist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'var/config/copilot.toml'
            path.parent.mkdir(parents=True)
            path.write_text('default_profile="allow-support"\n'
                            '[profiles.allow-support]\nallow_support=true\n')
            self.assertTrue(load_policy(root, None)['allow_support'])
            self.assertFalse((root / 'config/copilot.toml').exists())

    def test_global_assignment_is_bound_into_executable_groups(self):
        c = candidate()
        c.groups.append({'name': 'healer', 'operators': candidate(names=('A', 'B')).operators})
        matched = match_candidate(self.box, c, self.catalog)
        self.assertEqual(matched.support_operator, 'B')
        original = {'opers': c.operators, 'groups': [{'name': 'healer', 'opers': c.groups[0]['operators']}],
                    'actions': [{'name': 'healer'}]}
        bound = bind_formation(original, matched, self.catalog)
        self.assertEqual([o['name'] for o in bound['groups'][0]['opers']], ['B'])
        self.assertEqual(bound['actions'], original['actions'])
        self.assertEqual(len(original['groups'][0]['opers']), 2)

    def test_empty_groups_survive_query_full_match_and_binding(self):
        empty = {'name': 'choice', 'opers': []}
        for groups in ([empty, empty],
                       [empty, {'name': 'choice', 'opers': candidate(names=('B', 'A')).operators}, empty]):
            with self.subTest(groups=groups):
                content = {'stage_name': 'stage', 'doc': {'title': 'Empty groups'},
                           'opers': [], 'groups': groups, 'actions': [{'type': 'SpeedUp'}]}
                original = copy.deepcopy(content)
                catalog = StageCatalog([{'stageId': 'stage', 'code': 'DP-1'}])
                client = PrtsCopilotClient(catalog, opener=Opener(page([row(content)])))
                queried = CopilotCandidate(**client.query('DP-1')['candidates'][0])
                selected, _ = select_candidate(self.box, [queried], self.catalog, False)
                self.assertIsNotNone(selected)
                self.assertEqual(selected.status, 'exact')
                client = PrtsCopilotClient(catalog, opener=Opener({'status_code': 200, 'data': row(content)}))
                fetched = client.get(12, stage='DP-1')
                checked = match_candidate(self.box, full_candidate(fetched, queried), self.catalog)
                self.assertEqual(checked.to_dict(), selected.to_dict())
                bound = bind_formation(fetched, checked, self.catalog)
                self.assertEqual(bound['groups'][0], empty)
                self.assertEqual(bound['groups'][-1], empty)
                self.assertEqual(bound['actions'], content['actions'])
                self.assertEqual(content, original)
                self.assertEqual(fetched, original)
                if len(groups) == 3:
                    self.assertEqual(checked.assignments, {'group:1:choice': 'A'})
                    self.assertEqual([o['name'] for o in bound['groups'][1]['opers']], ['A'])
                else:
                    self.assertEqual(checked.assignments, {})
                    self.assertEqual(checked.slots, {})

    def test_complete_terminal_required(self):
        self.assertEqual(result(events())['status'], 'success')
        for i in range(len(events())):
            records = events()
            del records[i]
            self.assertEqual(result(records)['status'], 'failed', i)
        self.assertEqual(result([])['status'], 'failed')

    def test_raid_terminal_requires_bound_confirmation_before_formation(self):
        def reduce(records):
            return terminal_result(records, task_id=7, stage='stage',
                                   filename='/run/execution.json', raid=True)
        self.assertEqual(reduce(events())['status'], 'failed')
        records = events()
        records.insert(2, raid_confirmation())
        self.assertEqual(reduce(records)['status'], 'success')
        self.assertTrue(reduce(records)['raid_confirmed'])
        for changes in [{'taskid': 8}, {'uuid': 'other'}, {'taskchain': 'Custom'}]:
            changed = copy.deepcopy(records)
            changed[2]['details'].update(changes)
            self.assertEqual(reduce(changed)['status'], 'failed')
        for changes in [{'task': 'ChangeToRaidDifficulty'}, {'algorithm': 'JustReturn'},
                        {'action': 'ClickSelf'}, {'result': {}},
                        {'result': {'template': 'RaidDifficulty.png', 'score': 0.98}},
                        {'result': {'template': 'NormalDifficulty.png', 'score': True}}]:
            changed = copy.deepcopy(records)
            changed[2]['details']['details'].update(changes)
            self.assertEqual(reduce(changed)['status'], 'failed')
        for index in (0, 1, 3, 4, 5):
            changed = events()
            changed.insert(index, raid_confirmation())
            self.assertEqual(reduce(changed)['status'], 'failed')
        changed = events()
        changed.insert(2, {'message': 20001, 'details': {
            'uuid': 'device', 'taskid': 7, 'taskchain': 'Copilot', 'subtask': 'BattleFormationTask'}})
        changed.insert(3, raid_confirmation())
        self.assertEqual(reduce(changed)['status'], 'failed')

    def test_cli_forwards_explicit_raid_authorization(self):
        with patch('maa_planner.copilot_run.experiment', return_value={'status': 'success'}) as run, \
             patch('maa_planner.copilot_run.signal.signal'), patch('maa_planner.copilot_run.os.umask'), \
             redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--project-root', '/fixture', 'MN-EX-7', '--raid']), 0)
        self.assertTrue(run.call_args.kwargs['raid'])

    def test_cli_requires_explicit_medicine_permission(self):
        for flags, allowed in (([], False), (['--use-sanity-potion'], True)):
            with self.subTest(allowed=allowed), \
                 patch('maa_planner.copilot_run.experiment', return_value={'status': 'success'}) as run, \
                 patch('maa_planner.copilot_run.signal.signal'), patch('maa_planner.copilot_run.os.umask'), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(main(['--project-root', '/fixture', 'DV-8', *flags]), 0)
                self.assertIs(run.call_args.kwargs['use_sanity_potion'], allowed)

    def test_cli_defaults_to_trust_slots_and_allows_opt_out(self):
        for flags, enabled in (([], True), (['--no-add-trust'], False)):
            with self.subTest(enabled=enabled), \
                 patch('maa_planner.copilot_run.experiment', return_value={'status': 'success'}) as run, \
                 patch('maa_planner.copilot_run.signal.signal'), patch('maa_planner.copilot_run.os.umask'), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(main(['--project-root', '/fixture', 'YW-1', *flags]), 0)
                self.assertIs(run.call_args.kwargs['add_trust'], enabled)
                self.assertFalse(run.call_args.kwargs['use_sanity_potion'])

    def test_invalid_trust_choice_stops_before_device_or_box(self):
        for choice in (None, 0, 1, 'false'):
            with self.subTest(choice=choice), \
                 patch('maa_planner.copilot_run.load_policy', return_value={}), \
                 patch('maa_planner.copilot_run.device') as dev, \
                 patch('maa_planner.copilot_run.SklandBoxProvider') as provider, \
                 redirect_stderr(io.StringIO()):
                with self.assertRaises(ExperimentError):
                    experiment(Path('/fixture'), 'YW-1', None, add_trust=choice)
                dev.assert_not_called()
                provider.assert_not_called()

    def test_wrong_task_stage_file_device_cannot_prove_success(self):
        for change in ('task', 'device', 'file', 'stage'):
            records = events()
            if change in ('task', 'device'):
                records[3]['details']['taskid' if change == 'task' else 'uuid'] = 99
            else:
                records[1]['details']['details']['file_name' if change == 'file' else 'stage_name'] = 'wrong'
            self.assertEqual(result(records)['status'], 'failed')

    def test_failure_after_completion_vetoes_terminal(self):
        for message in (0, 1, 10000, 10004):
            self.assertEqual(result(events() + [{'message': message, 'details': {}}])['status'], 'failed')
        self.assertEqual(result(events() + [{'message': 20003, 'details': {'what': 'GameOffline'}}])['status'], 'failed')

    def test_reordered_or_duplicate_chains_fail(self):
        records = events()
        records[2], records[3] = records[3], records[2]
        self.assertEqual(result(records)['status'], 'failed')
        self.assertEqual(result(events() + events())['status'], 'failed')

    def test_lock_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            with device_lock(Path(tmp)):
                with self.assertRaises(ExperimentError):
                    with device_lock(Path(tmp)):
                        self.fail('concurrent device access')

    def test_worker_relative_artifacts_stay_inside_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / 'maa_planner'
            package.mkdir()
            (package / '__init__.py').touch()
            (package / 'copilot_core.py').write_text(
                "from pathlib import Path\nPath('debug').mkdir()\n"
                "Path('debug/map.fixture').write_text('synthetic core output')\n")
            run = root / 'attempt'
            run.mkdir()
            self.assertEqual(execute(root, run, 'fixture-device'), 0)
            self.assertTrue((run / 'debug/map.fixture').exists())
            self.assertFalse((root / 'debug').exists())

    def test_static_indices_not_box_or_array_order(self):
        catalog = build_catalog({'char_a': {'name': 'A', 'skills': [{'skillId': 's2'}, {'skillId': 's1'}]},
                                 'token_a': {'name': 'T', 'skills': [{'skillId': None}]}},
                                {'charEquip': {'char_a': ['mod2', 'mod1']}, 'equipDict': {
                                    'mod1': {'charEquipOrder': 2, 'typeName2': 'X'},
                                    'mod2': {'charEquipOrder': 1, 'typeName2': 'Y'}}},
                                {'chars': {'char_a': {'name': 'A'}, 'token_a': {'name': 'T'}}})
        self.assertEqual(catalog.resolve('A').skills, {1: 's2', 2: 's1'})
        self.assertEqual(catalog.resolve('A').modules, {1: 'mod1', 2: 'mod2'})
        self.assertIsNone(catalog.resolve('T'))

    def test_permanent_alias_requires_both_catalogs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'stages.json').write_text(json.dumps([{'code': 'NL-8', 'stageId': 'act13side_08_perm'}]))
            (root / 'Arknights-Tile-Pos').mkdir()
            path = root / 'Arknights-Tile-Pos/overview.json'
            path.write_text(json.dumps({'tile': {'code': 'NL-8', 'stageId': 'act13side_08'}}))
            catalog = StageCatalog.load(root / 'stages.json')
            self.assertEqual(catalog.resolve('act13side_08'), catalog.resolve('NL-8'))
            self.assertEqual(catalog.query_ids['act13side_08_perm'], 'act13side_08')
            path.write_text(json.dumps({'tile': {'code': 'NL-7', 'stageId': 'act13side_08'}}))
            self.assertEqual(StageCatalog.load(root / 'stages.json').query_ids, {})

    def test_video_guides_not_executable(self):
        video = dict(row(), type='VIDEO')
        client = PrtsCopilotClient(StageCatalog([{'code': '1-7', 'stageId': 'main_01-07'}]),
                                  opener=Opener(page([video])))
        self.assertEqual(client.query('1-7')['candidates'], [])

    def test_preflight_failure_records_reason_without_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('maa_planner.copilot_run.load_policy', return_value={'allow_support': False}), \
                 patch('maa_planner.copilot_run.command', return_value=' M tracked.py'), \
                 patch('maa_planner.copilot_run.device') as device:
                audit = experiment(root, 'NL-8', None)
            self.assertEqual(audit['failure_phase'], 'readiness')
            self.assertEqual(audit['status'], 'failed')
            self.assertTrue((Path(audit['run_dir']) / 'result.json').exists())
            device.assert_not_called()

    def test_cli_reports_stage_failure_without_echoing_private_worker_text(self):
        failure = {'status': 'failed', 'failure_phase': 'attempts', 'run_dir': '/fixture/run',
                   'error': 'navigation_failure', 'attempts': [
                       {'failure_phase': 'terminal', 'worker_phase': 'navigation',
                        'worker_exit_code': 1, 'failure': {'category': 'navigation_failure'},
                        'error': 'private-worker-message'}]}
        out, err = io.StringIO(), io.StringIO()
        with patch('maa_planner.copilot_run.experiment', return_value=failure), \
             patch('maa_planner.copilot_run.signal.signal'), \
             patch('maa_planner.copilot_run.os.umask'), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(['--project-root', '/fixture', 'NL-8']), 1)
        self.assertIn('游戏启动或关卡导航失败', err.getvalue())
        self.assertNotIn('private-worker-message', err.getvalue() + out.getvalue())
        self.assertEqual(json.loads(out.getvalue())['status'], 'failed')

    def test_failure_notices_distinguish_box_formation_and_proxy(self):
        self.assertIn('Box 同步失败', failure_message({'failure_phase': 'box'}))
        self.assertIn('编队不满足', failure_message({'failure': {'category': 'formation_missing_operator'}}))
        self.assertIn('代理', failure_message({'worker_phase': 'proxy_proof'}))
        self.assertIn('超时', failure_message({'worker_exit_code': 124}))

    def test_full_pipeline_binds_parameters_and_rejects_download_drift(self):
        for drift, proof_mode, potion, trust_override in (
                (False, False, False, {}), (True, False, False, {}),
                (False, True, False, {}), (False, False, True, {}), (True, False, True, {}),
                (False, False, False, {'add_trust': False})):
            trust = trust_override.get('add_trust', True)
            with self.subTest(drift=drift, proof_mode=proof_mode, potion=potion, trust=trust), tempfile.TemporaryDirectory() as tmp, ExitStack() as mocks:
                root = Path(tmp)
                (root / 'config').mkdir()
                for name, payload in (
                    ('var/state/runtime/maa-resource.json', {}),
                    ('var/data/resource/stages.json', [{'code': 'NL-8', 'stageId': 'stage', 'apCost': 18}]),
                    ('var/data/resource/battle_data.json', {}),
                ):
                    p = root / name
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(json.dumps(payload))
                def mock(name, **kw):
                    return mocks.enter_context(patch('maa_planner.copilot_run.' + name, **kw))
                mock('load_policy', return_value={'allow_support': not proof_mode})
                if proof_mode:
                    from tests.test_copilot_capability import fixture
                    _, _, proof_context = fixture()
                    mock('copilot_capability.prepare', return_value=proof_context)
                    mock('copilot_capability.scope', return_value=proof_context['activity_instance'])
                    mock('copilot_capability.load_config', return_value=type('Config', (), {
                        'client_type': 'Official', 'account': proof_context['account']})())
                mock('command', side_effect=['', 'fixture-head'])
                from tests.test_navigation import pipeline_catalog
                mock('load_navigation', side_effect=pipeline_catalog)
                mock('validate_runtime_receipt', return_value='fixture')
                mock('load_secret', return_value={})
                mock('SklandClient')
                mock('SklandBoxProvider').return_value.fetch_box.return_value = self.box
                mock('fetch_catalog', return_value=(self.catalog, {}))
                provider = mock('PrtsCopilotClient').return_value
                provider.query.return_value = {'candidates': [candidate().to_dict()], 'page': 1}
                provider.get.return_value = {'stage_name': 'stage', 'opers': candidate().operators,
                                             'actions': [{'type': 'SkillDaemon'}]}
                if drift:
                    provider.get.return_value['opers'] = candidate(names=('B',)).operators
                @contextmanager
                def fake_device(*_):
                    yield 'fixture-device'
                dev = mock('device', side_effect=fake_device)
                def fake_execute(root, run, address, *, interpreter):
                    self.assertEqual(interpreter, sys.executable)
                    params = json.loads((run / 'params.json').read_text())
                    self.assertEqual(params['loop_times'], 1)
                    self.assertIs(params['use_sanity_potion'], potion)
                    self.assertIs(params['add_trust'], trust)
                    self.assertTrue(params['formation'])
                    execution = json.loads((run / 'execution.json').read_text())
                    self.assertEqual(execution['opers'], candidate().operators)
                    self.assertEqual(execution['actions'], [{'type': 'SkillDaemon'}])
                    self.assertNotIn('add_trust', execution)
                    tasks = json.loads((run / 'navigation/resource/tasks/tasks.json').read_text())
                    self.assertEqual(tasks['Copilot@EndOfAction']['postDelay'], 2500)
                    self.assertEqual(tasks['Copilot@EndOfAction']['next'], [
                        'Copilot@StageDrops-Stars-3', 'Copilot@StageDrops-Stars-Adverse',
                        'Copilot@StageDrops-Stars-2', 'Copilot@StageDrops-Stars-0'])
                    self.assertNotIn('Copilot@StageDrops-Stars-3', tasks)
                    self.assertNotIn('Copilot@StageDrops-Stars-Adverse', tasks)
                    self.assertEqual(tasks['Copilot@StageDrops-Stars-2']['templThreshold'], 0.8)
                    self.assertEqual(tasks['Copilot@StageDrops-Stars-2']['action'], 'Stop')
                    self.assertEqual(tasks['Copilot@StageDrops-Stars-2']['next'], [])
                    for task in ('UseStone', 'StoneConfirm', 'StoneConfirmWait'):
                        self.assertEqual(tasks[task]['action'], 'Stop')
                        self.assertEqual(tasks[task]['next'], [])
                    self.assertFalse(params['ignore_requirements'])
                    self.assertEqual(params['support_unit_usage'], 0)
                    self.assertEqual(len(params['copilot_list']), 1)
                    self.assertFalse(params['copilot_list'][0]['is_raid'])
                    from tests.test_copilot_proof import observations
                    records = fixture()[0] if proof_mode else observations()
                    for record in records:
                        record.update(run_id=run.name, recorded_ns=time.monotonic_ns())
                    for record in records:
                        if record['details'].get('what') == 'CopilotListLoadTaskFileSuccess':
                            record['details']['details']['file_name'] = str(run / 'execution.json')
                    (run / 'callbacks.jsonl').write_text('\n'.join(json.dumps(e) for e in records))
                    (run / 'task-id.json').write_text('7')
                    return 0
                mock('execute', side_effect=fake_execute)
                notice = io.StringIO()
                with redirect_stderr(notice), patch('builtins.input', side_effect=AssertionError('No confirmation prompt')):
                    audit = experiment(root, 'NL-8', None, prove_capability=proof_mode,
                                       use_sanity_potion=potion, copilot_id=1,
                                       exclude_copilot_ids=[999], **trust_override)
                self.assertEqual(audit['authorization']['copilot_id'], 1)
                self.assertEqual(audit['authorization']['exclude_copilot_ids'], [999])
                self.assertEqual(audit['authorization']['medicine'], 'as_needed' if potion else 0)
                self.assertEqual(audit['authorization']['stone'], 0)
                self.assertIs(audit['authorization']['add_trust'], trust)
                self.assertEqual(notice.getvalue().strip(), ACCOUNT_NOTICE)
                self.assertEqual(audit['status'], 'failed' if drift else 'success')
                if drift:
                    dev.assert_not_called()
                    self.assertEqual(audit['attempts'][0]['failure_phase'], 'download_recheck')
                else:
                    self.assertTrue(audit['attempts'][0]['battle_proof']['three_star'])
                    self.assertEqual(audit['attempts'][0]['battle_proof']['ledger_recorded'], proof_mode)
                    self.assertEqual((root / 'var/state/planner/capabilities.json').exists(), proof_mode)
                    if proof_mode:
                        self.assertEqual(audit['attempts'][0]['battle_proof']['account_binding'], 'user_managed')
                    self.assertFalse((root / 'var/state/copilot-account-binding.json').exists())
                self.assertNotIn('private', json.dumps(audit))


class CopilotStaticCacheTests(unittest.TestCase):
    def test_fetch_catalog_reuses_verified_revision_cache_and_refetches_tampered_bytes(self):
        from maa_planner.copilot_static import fetch_catalog
        from maa_planner.util import sha256_bytes

        chars = {'char_001_a': {'name': 'Alpha', 'skills': [{'skillId': 'sk_1'}]}}
        equips = {'charEquip': {'char_001_a': ['eq_x']}, 'equipDict': {'eq_x': {'typeName2': 'X'}}}
        battle = {'chars': {'char_001_a': {'name': 'Alpha'}}}
        payloads = {
            'character_table.json': json.dumps(chars).encode(),
            'uniequip_table.json': json.dumps(equips).encode(),
        }
        calls = []

        class FakeResp:
            def __init__(self, raw):
                self.raw = raw
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, _limit):
                return self.raw

        class FakeOpener:
            def open(self, url, timeout=30):
                calls.append(url)
                name = url.rsplit('/', 1)[-1]
                return FakeResp(payloads[name])

        rev = 'b' * 40
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            cat1, ev1 = fetch_catalog(battle, cache_dir=cache, revision=rev, opener=FakeOpener())
            self.assertEqual(len(calls), 2)
            self.assertTrue(all(f'/{rev}/' in u for u in calls))
            self.assertEqual(cat1.resolve('Alpha').modules, {1: 'eq_x'})
            self.assertFalse(ev1['character_table.json'].get('cached', False))

            # Second call with exact revision reuses verified cache without network.
            cat2, ev2 = fetch_catalog(battle, cache_dir=cache, revision=rev, opener=FakeOpener())
            self.assertEqual(len(calls), 2)
            self.assertTrue(ev2['character_table.json']['cached'])
            self.assertEqual(ev2['character_table.json']['sha256'], sha256_bytes(payloads['character_table.json']))
            self.assertEqual(cat2.resolve('Alpha').skills, {1: 'sk_1'})

            # Tampered cache bytes are rejected and refetched from pinned revision.
            (cache / 'character_table.json').write_bytes(b'{"tampered": true}')
            fetch_catalog(battle, cache_dir=cache, revision=rev, opener=FakeOpener())
            self.assertEqual(len(calls), 3)


if __name__ == '__main__':
    unittest.main()
