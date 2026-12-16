"""One disposable MaaCore process, with raw structured callbacks per attempt."""
from __future__ import annotations

import ctypes as C
import json
import math
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .navigation_layouts import DV_SPECIAL_ACCESS, navigation_layout, stage_panel_tasks
from .navigation_catalog import RESOURCE_LAYERS

def launch_game(address):
    """Wait for Android's actual launch result; am may exit zero on errors."""
    result = subprocess.run(
        ['/usr/bin/adb', '-s', address, 'shell', 'am', 'start', '-W', '-n',
         'com.hypergryph.arknights/com.u8.sdk.U8UnityContext'],
        capture_output=True, text=True, timeout=60, check=True)
    lines = result.stdout.splitlines()
    if 'Status: ok' not in lines or 'Complete' not in lines or any(
            line.startswith('Error') for line in lines):
        raise RuntimeError('Android did not confirm game launch')


def home_recognized(message, value):
    details = value.get('details', {})
    return (message == 20001 and value.get('taskchain') == 'Custom'
            and value.get('subtask') == 'ProcessTask'
            and details.get('task') == 'Home' and details.get('action') == 'Stop'
            and details.get('algorithm') == 'MatchTemplate'
            and details.get('result', {}).get('template') == 'SwitchTheme@ToggleSettingsMenu.png')


def map_recognized(message, value, code):
    """Require the requested stage in the detail panel, not a map prefix."""
    details = value.get('details', {})
    result = details.get('result', {})
    return (message == 20002 and value.get('taskchain') == 'Custom'
            and value.get('subtask') == 'ProcessTask'
            and details.get('task') == 'ZootdStageConfirmed'
            and details.get('algorithm') == 'OcrDetect'
            and details.get('action') == 'DoNothing'
            and result.get('text') in (code, code.replace('-', '')))


def device_statistics(msg, value, uuid):
    return (msg == 2 and value.get('uuid') == uuid
            and value.get('what') in ('ScreencapCost', 'EmulatorFPS')
            and set(value) == {'uuid', 'what', 'details'} and isinstance(value['details'], dict))


def special_panel_complete(events, *, task_id, code, route=None):
    """Require marker, available start and exact title in one finished Custom."""
    if navigation_layout(route) != DV_SPECIAL_ACCESS or route['code'] != code:
        return False
    active = None
    observed = 0
    completed = finished = False
    expected = [('ZootdSpecialPanel', ('SPECIAL ACCESS CONTENT',)),
                ('ZootdSpecialStart', ('开始行动',)),
                ('ZootdSpecialStageConfirmed', (code, code.replace('-', '')))]
    for event in events:
        msg, value = event['message'], event['details']
        if (msg in (0, 1, 10000, 10004, 20000, 20004)
                or value.get('what') in ('GameOffline', 'Disconnect', 'Reconnecting', 'ExceededLimit')
                or value.get('taskchain') in ('Fight', 'Copilot')):
            return False
        if active is not None and not finished and device_statistics(msg, value, active[0]):
            continue
        key = (value.get('uuid'), value.get('taskid'))
        if (value.get('taskchain') != 'Custom' or type(key[1]) is not int or key[1] != task_id
                or not isinstance(key[0], str) or not key[0]):
            return False
        if msg == 10001:
            if active is not None:
                return False
            active = key
        elif key != active or finished:
            return False
        if completed and msg != 3:
            return False
        detail = value.get('details', {})
        if msg == 20002 and detail.get('task') in {name for name, _ in expected}:
            if (observed >= len(expected) or value.get('first') != ['ZootdNavigate']
                    or value.get('subtask') != 'ProcessTask'
                    or detail.get('task') != expected[observed][0]
                    or detail.get('algorithm') != 'OcrDetect' or detail.get('action') != 'DoNothing'
                    or detail.get('result', {}).get('text') not in expected[observed][1]):
                return False
            observed += 1
        if msg == 10002:
            if observed != len(expected) or completed:
                return False
            completed = True
        if msg == 3:
            if (not completed or value.get('finished_tasks') != [task_id]
                    or any(type(t) is not int for t in value['finished_tasks'])):
                return False
            finished = True
    return finished


def _startup_runout(value):
    """Native ProcessTask reports Runout, not failure, when a limit is reached."""
    detail = value.get('details', {})
    return (value.get('taskchain') == 'StartUp' and value.get('subtask') == 'ProcessTask'
            and value.get('what') == 'ExceededLimit' and isinstance(detail, dict)
            and isinstance(detail.get('task'), str) and bool(detail['task'].strip())
            and type(detail.get('exec_times')) is int
            and type(detail.get('max_times')) is int
            and detail['exec_times'] >= detail['max_times'] >= 0
            and detail.get('action') is None)


def _setup_guard_stop(message, value):
    """The worker deliberately stops its home and terminal recognition guards."""
    detail = value.get('details', {})
    return ((value.get('first') == ['Home', 'Home@ReturnButtons']
             and home_recognized(message, value))
            or (message == 20001 and value.get('taskchain') == 'Custom'
                and value.get('subtask') == 'ProcessTask' and value.get('first') == ['Terminal-Entry']
                and detail.get('task') == 'Stop' and detail.get('algorithm') == 'JustReturn'
                and detail.get('action') == 'Stop'))


def _official_swipe_runout(chain, notification, code, route, active):
    """A bounded chapter swipe may end normally before the official stage click."""
    if (not route or route.get('provider') != 'maa' or route.get('code') != code
            or not active or not active[0] or active[1] < 0):
        return False
    # Require the observed final swipe pair, its Runout, and the whole
    # continuation through the exact map click and detail in this same chain.
    swipe = 'ChapterSwipeToTheRight'
    opening = f"{code}@{code.split('-')[0]}-OpenOpt"
    expected = [
        (20001, opening, swipe, 'Swipe', 'JustReturn'),
        (20002, opening, swipe, 'Swipe', 'JustReturn'),
        (20003, opening, swipe, None, None),
        (20002, code, code, 'DoNothing', 'JustReturn'),
        (20001, code, 'SideStoryStage', 'ClickSelf', 'OcrDetect'),
        (20002, code, 'SideStoryStage', 'ClickSelf', 'OcrDetect'),
        (20002, 'ZootdNavigate', 'ZootdNavigate', 'DoNothing', 'JustReturn'),
        (20001, 'ZootdNavigate', 'ZootdStageConfirmed', 'DoNothing', 'OcrDetect'),
        (20002, 'ZootdNavigate', 'ZootdStageConfirmed', 'DoNothing', 'OcrDetect'),
        (10002, None, None, None, None),
        (3, None, None, None, None),
    ]
    sequence = [e for e in chain
                if not device_statistics(e['message'], e['details'], active[0])][-len(expected):]
    if len(sequence) != len(expected) or sequence[2] is not notification:
        return False
    limit = notification['details']['details'].get('max_times')
    if type(limit) is not int or limit <= 0:
        return False
    for event, (msg, first, task, action, algorithm) in zip(sequence, expected):
        value = event['details']
        if (event['message'] != msg or value.get('taskchain') != 'Custom'
                or type(value.get('taskid')) is not int
                or (value.get('uuid'), value.get('taskid')) != active):
            return False
        if not task:
            continue  # The caller validates the final task list.
        detail = value.get('details')
        if (not isinstance(detail, dict) or value.get('subtask') != 'ProcessTask'
                or value.get('first') != [first] or detail.get('task') != task
                or detail.get('action') != action or detail.get('algorithm') != algorithm):
            return False
        if task == swipe:
            if (value.get('pre_task') != f'{code}@{swipe}'
                    or any(type(detail.get(k)) is not int or detail[k] != limit
                           for k in ('exec_times', 'max_times'))):
                return False
        elif algorithm == 'OcrDetect':
            result = detail.get('result')
            if not isinstance(result, dict) or result.get('text') != code:
                return False
    return True


def navigation_complete(events, code, *, route=None):
    """Bind target OCR to the same completed Custom chain and final task list."""
    active = completed = None
    matched = finished = False
    chain_start = 0
    startup = transition_device = None
    startup_process_ids = set()
    startup_completed = startup_transition = False
    for index, event in enumerate(events):
        msg, value = event['message'], event['details']
        key = (value.get('uuid'), value.get('taskid'))
        detail = value.get('details', {})
        if (msg == 20003 and value.get('what') == 'ExceededLimit'
                and isinstance(detail, dict) and not matched
                and _official_swipe_runout(events[chain_start:], event, code, route, active)):
            continue
        if (msg == 20003 and startup is not None and not startup_completed
                and key[0] == startup[0] and type(key[1]) is int
                and key[1] in startup_process_ids and _startup_runout(value)):
            # A Runout notification follows an observed native ProcessTask;
            # it is harmless only if the enclosing StartUp later completes.
            startup_transition = True
            transition_device = startup[0]
            continue
        if (msg in (0, 1, 10000, 10004, 20000, 20004)
                or value.get('what') in ('GameOffline', 'Disconnect', 'Reconnecting', 'ExceededLimit')
                or (msg == 20003 and isinstance(detail, dict)
                    and ('exec_times' in detail or 'max_times' in detail))
                or (isinstance(detail, dict) and detail.get('action') == 'Stop'
                    and (type(key[1]) is not int or key[1] < 0 or key != active
                         or matched or not _setup_guard_stop(msg, value)))
                or value.get('taskchain') in ('Fight', 'Copilot')):
            return False
        if msg == 10001:
            if startup_transition or (transition_device is not None and key[0] != transition_device):
                return False
            startup = key if (value.get('taskchain') == 'StartUp' and type(key[1]) is int
                              and key[1] >= 0 and isinstance(key[0], str) and key[0]) else None
            startup_process_ids.clear()
            startup_completed = False
            completed = None
            finished = False
            active = key if (value.get('taskchain') == 'Custom' and type(key[1]) is int
                             and isinstance(key[0], str) and key[0]) else None
            matched = False
            chain_start = index
        if startup is not None and key[0] == startup[0] and value.get('taskchain') == 'StartUp':
            if (msg in (20001, 20002) and value.get('subtask') == 'ProcessTask'
                    and type(key[1]) is int and key[1] >= 0 and not startup_completed):
                startup_process_ids.add(key[1])
            if msg == 10002 and type(key[1]) is int and key == startup:
                startup_completed = True
        if msg == 3 and startup is not None:
            if startup_transition:
                if (not startup_completed or type(key[1]) is not int or key != startup
                        or value.get('taskchain') != 'StartUp'
                        or value.get('finished_tasks') != [startup[1]]
                        or type(value['finished_tasks'][0]) is not int):
                    return False
                startup_transition = False
            startup = None
        if (active is not None and key == active and value.get('first') == ['ZootdNavigate']
                and map_recognized(msg, value, code)):
            matched = True
        if msg == 10002 and key == active and matched and value.get('taskchain') == 'Custom':
            completed = active
        if msg == 3 and completed is not None:
            finished = (key == completed and value.get('taskchain') == 'Custom'
                        and value.get('finished_tasks') == [completed[1]]
                        and type(value['finished_tasks'][0]) is int)
        if (msg == 3 and active is not None and special_panel_complete(
                events[chain_start:index + 1], task_id=active[1], code=code, route=route)):
            finished = True
    return finished and not startup_transition


def callbacks_are_fresh(events, *, run_id, started_ns, finished_ns):
    if (not isinstance(events, list) or not events or not isinstance(run_id, str) or not run_id
            or type(started_ns) is not int or type(finished_ns) is not int
            or not 0 < started_ns <= finished_ns):
        return False
    previous = started_ns
    for index, event in enumerate(events):
        if (not isinstance(event, dict) or event.get('run_id') != run_id
                or type(event.get('sequence')) is not int or event['sequence'] != index
                or type(event.get('recorded_ns')) is not int
                or not previous <= event['recorded_ns'] <= finished_ns
                or type(event.get('message')) is not int
                or not isinstance(event.get('details'), dict)
                or not isinstance(event['details'].get('details', {}), dict)):
            return False
        previous = event['recorded_ns']
    return True


def raid_recognized(message, value, *, tasks=('RaidConfirm', 'Copilot@RaidConfirm')):
    """MAA's native confirmation observes the button for returning to normal."""
    details = value.get('details', {})
    result = details.get('result', {})
    return (message == 20002 and value.get('subtask') == 'ProcessTask'
            and details.get('task') in tasks
            and details.get('algorithm') == 'MatchTemplate'
            and details.get('action') == 'DoNothing'
            and isinstance(result, dict)
            and result.get('template') in ('NormalDifficulty.png', 'NormalDifficulty-Chapter15.png')
            and type(result.get('score')) in (int, float)
            and math.isfinite(result['score']) and 0 < result['score'] <= 1)


def raid_preflight_complete(events, *, task_id, code):
    """Authorize dispatch only after target + mode in one completed Custom."""
    active = None
    stage = confirmed = completed = finished = False
    for event in events:
        msg, value = event['message'], event['details']
        if (msg in (0, 1, 10000, 10004, 20000, 20004)
                or value.get('what') in ('GameOffline', 'Disconnect', 'Reconnecting', 'ExceededLimit')
                or value.get('taskchain') in ('Fight', 'Copilot')):
            return False
        # Native device statistics have no task identity and can arrive between
        # Custom callbacks or just after their terminal. They cannot establish
        # stage, mode or completion, and remain bound to the same device.
        if active is not None and device_statistics(msg, value, active[0]):
            continue
        key = (value.get('uuid'), value.get('taskid'))
        if (value.get('taskchain') != 'Custom' or type(key[1]) is not int or key[1] != task_id
                or not isinstance(key[0], str) or not key[0]):
            return False
        if msg == 10001:
            if active is not None:
                return False
            active = key
        elif key != active or finished:
            return False
        if completed and msg != 3:
            return False
        detail = value.get('details', {})
        if msg == 20002:
            if completed or value.get('first') != ['ZootdRaidPreflight']:
                return False
            if (detail.get('task') == 'ZootdRaidPreflight'
                    and value.get('subtask') == 'ProcessTask'
                    and detail.get('algorithm') == 'OcrDetect' and detail.get('action') == 'DoNothing'
                    and detail.get('result', {}).get('text') in (code, code.replace('-', ''))):
                stage = True
            if confirmed:
                return False
            if raid_recognized(msg, value, tasks=('ZootdRaidConfirmed',)):
                if not stage:
                    return False
                confirmed = True
        if msg == 10002:
            if completed or not stage or not confirmed:
                return False
            completed = True
        if msg == 3:
            if (not completed or value.get('finished_tasks') != [task_id]
                    or any(type(t) is not int for t in value['finished_tasks'])):
                return False
            finished = True
    return finished


def two_star_recognized(message, value):
    return _unsuccessful_stars_recognized(message, value, 2)


def zero_star_recognized(message, value):
    return _unsuccessful_stars_recognized(message, value, 0)


def _unsuccessful_stars_recognized(message, value, stars):
    details = value.get('details', {})
    result = details.get('result', {})
    return (message == 20002 and value.get('subtask') == 'ProcessTask'
            and value.get('first') == ['Copilot@WaitUntilEndOfAction']
            and details.get('task') in (f'StageDrops-Stars-{stars}', f'Copilot@StageDrops-Stars-{stars}')
            and details.get('algorithm') == 'MatchTemplate'
            and details.get('action') == 'DoNothing' and isinstance(result, dict)
            and result.get('template') == f'StageDrops-Stars-{stars}.png'
            and type(result.get('score')) in (int, float)
            and math.isfinite(result['score']) and 0.8 <= result['score'] <= 1)


def formation_auxiliary(message, value, *, device_uuid):
    """Recognize native default-ID formation UI helpers, never task evidence."""
    detail = value.get('details', {})
    if not (isinstance(device_uuid, str) and bool(device_uuid)
            and message in (20001, 20002) and value.get('uuid') == device_uuid
            and value.get('taskchain') == 'Copilot'
            and type(value.get('taskid')) is int and value['taskid'] == 0
            and value.get('subtask') == 'ProcessTask' and value.get('class') == 'asst::ProcessTask'
            and not value.get('why') and not value.get('what')):
        return False
    task, first, previous = detail.get('task'), value.get('first'), value.get('pre_task')
    action, algorithm, result = detail.get('action'), detail.get('algorithm'), detail.get('result')
    if task in {'BattleQuickFormationSkill-SwipeToTheDown', 'SupportList-MoveToHead', 'SupportList-MoveRight'}:
        return (first == [task] and previous == '' and action == 'Swipe'
                and algorithm == 'JustReturn' and result == {})
    refresh = ['SupportList-RefreshAfterCooldown']
    if task == 'SupportList-RefreshAfterCooldown':
        return (first == refresh and previous == '' and action == 'DoNothing'
                and algorithm == 'JustReturn' and result == {})
    if task == 'Stop':
        return (message == 20001 and first == refresh and previous == 'SupportList-Refresh'
                and action == 'Stop' and algorithm == 'JustReturn' and result == {})
    if (algorithm != 'MatchTemplate' or not isinstance(result, dict)
            or type(result.get('score')) not in (int, float)
            or not math.isfinite(result['score']) or not 0 < result['score'] <= 1):
        return False
    if task == 'SupportList-Refresh':
        return (first == refresh and previous == 'SupportList-RefreshAfterCooldown'
                and action == 'ClickSelf' and result.get('template') == 'SupportList-Refresh.png')
    if task == 'SupportList-DetailPanel-Leave':
        return (first == [task] and previous == '' and action == 'ClickRect'
                and result.get('template') == 'SupportList-DetailPanel-Flag.png')
    if task in ('SupportList-DetailPanel-Flag', 'SupportList-DetailPanel-Confirm'):
        expected_first = ([task, task + '@LoadingText'] if task.endswith('-Flag') else [task])
        return (first == expected_first and previous == ''
                and action == ('DoNothing' if task.endswith('-Flag') else 'ClickSelf')
                and result.get('template') == 'SupportList-DetailPanel-Flag.png')
    if task in ('SupportList-SelectRole', 'SupportList-RoleSelected'):
        for role in ('Pioneer', 'Warrior', 'Tank', 'Sniper', 'Caster', 'Medic', 'Support', 'Special'):
            selected, select = f'{role}@SupportList-RoleSelected', f'{role}@SupportList-SelectRole'
            if first == [selected, select]:
                return (previous in ('', select) and result.get('template') == f'{role}@{task}.png'
                        and action == ('ClickSelf' if task == 'SupportList-SelectRole' else 'DoNothing'))
    return False


def terminal_result(events: list[dict], *, task_id: int, stage: str, filename: str, raid=False) -> dict:
    active = None
    loaded = formed = battled = completed = all_done = False
    raid_confirmed = forming = False
    errors = []
    for event in events:
        msg, value = event['message'], event['details']
        if msg in (0, 1, 10000, 10004) or value.get('what') == 'GameOffline':
            errors.append(value.get('what', str(msg)))
        if msg == 10001 and value.get('taskchain') == 'Copilot':
            if active is not None or value.get('taskid') != task_id or not value.get('uuid'):
                errors.append('unexpected_copilot_chain')
            active = (value.get('uuid'), value.get('taskid'))
        bound = (active is not None and active == (value.get('uuid'), value.get('taskid'))
                 and value.get('taskchain') == 'Copilot' and not completed)
        detail = value.get('details', {})
        if bound and battled and (two_star_recognized(msg, value) or zero_star_recognized(msg, value)):
            errors.append('non_three_star_result')
        if bound and msg == 20003 and value.get('what') == 'CopilotListLoadTaskFileSuccess':
            loaded = detail.get('stage_name') == stage and detail.get('file_name') == filename
        if bound and loaded and not forming and not formed and raid_recognized(msg, value):
            raid_confirmed = True
        if bound and msg == 20001 and value.get('subtask') == 'BattleFormationTask':
            forming = True
        if bound and msg == 20002:
            if value.get('subtask') == 'BattleFormationTask':
                formed = loaded and (not raid or raid_confirmed)
            if value.get('subtask') == 'BattleProcessTask':
                battled = formed
        if bound and msg == 10002:
            completed = loaded and formed and battled
        if msg == 3:
            all_done = completed and task_id in value.get('finished_tasks', [])
    success = all_done and not errors
    return {'status': 'success' if success else 'failed', 'loaded': loaded,
            'raid': raid, 'raid_confirmed': raid_confirmed,
            'formation_completed': formed, 'battle_completed': battled,
            'chain_completed': completed, 'all_tasks_completed': all_done,
            'errors': errors, 'task_id': task_id}


def _worker(root: Path, run: Path, address: str, progress: dict) -> int:
    callback_type = C.CFUNCTYPE(None, C.c_int32, C.c_char_p, C.c_void_p)
    lib = C.CDLL(str(root / 'var/data/lib/libMaaCore.so'))
    signatures = {
        'AsstSetUserDir': ([C.c_char_p], C.c_uint8),
        'AsstLoadResource': ([C.c_char_p], C.c_uint8),
        'AsstCreateEx': ([callback_type, C.c_void_p], C.c_void_p),
        'AsstSetInstanceOption': ([C.c_void_p, C.c_int32, C.c_char_p], C.c_uint8),
        'AsstConnect': ([C.c_void_p, C.c_char_p, C.c_char_p, C.c_char_p], C.c_uint8),
        'AsstAppendTask': ([C.c_void_p, C.c_char_p, C.c_char_p], C.c_int32),
        'AsstStart': ([C.c_void_p], C.c_uint8),
        'AsstRunning': ([C.c_void_p], C.c_uint8),
        'AsstStop': ([C.c_void_p], C.c_uint8),
        'AsstDestroy': ([C.c_void_p], None),
        'AsstAsyncScreencap': ([C.c_void_p, C.c_uint8], C.c_int32),
        'AsstGetImage': ([C.c_void_p, C.c_void_p, C.c_uint64], C.c_uint64),
    }
    for name, (args, result) in signatures.items():
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, result

    route = json.loads((run / 'navigation.json').read_bytes())
    proof_context = None
    if (run / 'proof-context.json').exists():
        proof_context = json.loads((run / 'proof-context.json').read_bytes())
    callback_failed = threading.Event()
    mutex = threading.Lock()
    chains = []
    records = []
    sequence = 0
    map_observed = threading.Event()
    home_observed = threading.Event()
    locked_observed = threading.Event()
    encrypted_observed = threading.Event()
    reconstruction_observed = threading.Event()
    leak_guard = None
    imperfect_result = threading.Event()
    with (run / 'callbacks.jsonl').open('x') as output:
        @callback_type
        def callback(msg, raw, _):
            nonlocal sequence
            try:
                value = json.loads(raw)
                with mutex:
                    record = {'run_id': run.name, 'sequence': sequence,
                              'recorded_ns': time.monotonic_ns(), 'message': msg, 'details': value}
                    output.write(json.dumps(record, ensure_ascii=False) + '\n')
                    records.append(record)
                    sequence += 1
                    output.flush()
                    if leak_guard is not None:
                        leak_guard.observe(msg, value)
                        detail = value.get('details', {})
                        if (msg == 20001 and value.get('taskchain') == 'Copilot'
                                and value.get('taskid') == leak_guard.task_id
                                and value.get('uuid') == leak_guard.uuid
                                and detail.get('task') == 'StageDrops-Stars-2'
                                and detail.get('action') == 'Stop'
                                and detail.get('algorithm') == 'MatchTemplate'
                                and detail.get('result', {}).get('template') == 'StageDrops-Stars-2.png'):
                            imperfect_result.set()
                    if home_recognized(msg, value):
                        home_observed.set()
                    if (msg == 20002 and value.get('details', {}).get('task') == 'ZootdNavigationLocked'
                            and value.get('details', {}).get('result', {}).get('text') in route.get('locked_texts', [])):
                        locked_observed.set()
                    if map_recognized(msg, value, route['code']):
                        map_observed.set()
                    if (msg == 20002 and value.get('taskchain') == 'Custom'
                            and value.get('subtask') == 'ProcessTask'
                            and value.get('details', {}).get('task') == 'ZootdEncryptedRecordPage'
                            and value['details'].get('algorithm') == 'OcrDetect'
                            and value['details'].get('action') == 'DoNothing'):
                        encrypted_observed.set()
                    if (msg == 20002 and value.get('taskchain') == 'Custom'
                            and value.get('subtask') == 'ProcessTask'
                            and value.get('details', {}).get('task') == 'ZootdEncryptedReconstruct'
                            and value['details'].get('algorithm') == 'OcrDetect'
                            and value['details'].get('action') == 'ClickSelf'
                            and value['details'].get('result', {}).get('text') == '事件重构'):
                        reconstruction_observed.set()
                    if msg in (0, 1, 10000, 10002, 10004):
                        chains.append((msg, value.get('taskid')))
            except Exception:
                callback_failed.set()

        def check(ok):
            if not ok:
                raise RuntimeError('MaaCore operation failed')

        check(lib.AsstSetUserDir(str(run).encode()))
        resources = RESOURCE_LAYERS
        for resource in resources:
            check(lib.AsstLoadResource(str(root / resource).encode()))
        check(lib.AsstLoadResource(str(run / 'navigation').encode()))
        handle = lib.AsstCreateEx(callback, None)
        check(handle)
        # Parent sends TERM on timeout/interruption; stop before releasing lock.
        def cancelled(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, cancelled)
        try:
            for key, value in ((2, b'maatouch'), (3, b'0'), (4, b'0'), (5, b'0')):
                check(lib.AsstSetInstanceOption(handle, key, value))
            progress['phase'] = 'adb'
            check(lib.AsstConnect(handle, b'/usr/bin/adb', address.encode(), b'General'))
            intentional_stop_task_id = None
            def run_task(kind, params):
                task = lib.AsstAppendTask(handle, kind, params)
                check(task)
                check(lib.AsstStart(handle))
                while lib.AsstRunning(handle):
                    check(not callback_failed.is_set())
                    time.sleep(0.2)
                with mutex:
                    check((10002, task) in chains and not any(
                        m in (0, 1, 10000, 10004)
                        and (m, identity) != (10004, intentional_stop_task_id)
                        for m, identity in chains))
                check(not callback_failed.is_set())
                return task

            navigation_attempt = 0
            special_panel_observed = False

            def navigate():
                nonlocal navigation_attempt, special_panel_observed
                navigation_attempt += 1
                special_panel_observed = False
                from .navigation_vision import scan_map
                import cv2
                import numpy as np

                def overlay(tasks):
                    directory = run / 'navigation-vision-overlay/resource/tasks'
                    directory.mkdir(parents=True, exist_ok=True)
                    (directory / 'tasks.json').write_text(json.dumps(tasks))
                    check(lib.AsstLoadResource(str(directory.parent.parent).encode()))

                def capture():
                    check(lib.AsstAsyncScreencap(handle, True))
                    buffer = C.create_string_buffer(8 * 1024 * 1024)
                    size = lib.AsstGetImage(handle, buffer, len(buffer))
                    check(0 < size <= len(buffer))
                    image = cv2.imdecode(np.frombuffer(buffer.raw[:size], dtype=np.uint8), cv2.IMREAD_COLOR)
                    check(image is not None and image.shape[:2] == (720, 1280))
                    return image

                def click_and_confirm(rect):
                    nonlocal special_panel_observed
                    map_observed.clear()
                    special_panel_observed = False
                    overlay({
                        'ZootdNavigate': {'algorithm': 'JustReturn', 'next': ['ZootdVisionClick']},
                        'ZootdVisionClick': {'algorithm': 'JustReturn', 'action': 'ClickRect',
                                            'specificRect': rect, 'postDelay': 700,
                                            'next': stage_panel_tasks(route)}})
                    confirm_navigation()
                    return map_observed.is_set()

                def confirm_navigation():
                    nonlocal special_panel_observed
                    with mutex:
                        first = len(records)
                    task_id = run_task(b'Custom', b'{"task_names":["ZootdNavigate"]}')
                    with mutex:
                        events = records[first:]
                        special_panel_observed = special_panel_complete(
                            events, task_id=task_id, code=route['code'], route=route)
                        if navigation_complete(events, route['code'], route=route):
                            map_observed.set()
                        else:
                            map_observed.clear()

                def swipe(index):
                    # Reuse installed MAA swipe geometry. Move right once, then
                    # scan left; stop early when consecutive images do not move.
                    base = 'ChapterSwipeToTheRight' if index == 0 else 'StageNavigationSlowlySwipeLeft'
                    overlay({'ZootdVisionSwipe': {'baseTask': base, 'next': [],
                                                 'maxTimes': 1, 'exceededNext': []}})
                    run_task(b'Custom', b'{"task_names":["ZootdVisionSwipe"]}')

                map_observed.clear()
                locked_observed.clear()
                encrypted_observed.clear()
                reconstruction_observed.clear()
                check(lib.AsstLoadResource(str(run / 'navigation').encode()))
                confirm_navigation()
                if locked_observed.is_set() or (encrypted_observed.is_set() and not reconstruction_observed.is_set()):
                    progress['phase'] = 'stage_locked'
                    raise RuntimeError('Stage prerequisite is locked')
                if not map_observed.is_set():
                    if route.get('provider') == 'maa':
                        raise RuntimeError('Installed navigation did not prove the requested detail')
                    if not scan_map([root / path / 'resource' for path in resources], route['code'],
                                    run / f'map-vision-{navigation_attempt}',
                                    capture=capture, click_and_confirm=click_and_confirm, swipe=swipe):
                        progress['phase'] = 'stage_not_found_on_map'
                        raise RuntimeError('Stage not found on map')
                check(map_observed.is_set())

            # Separate task starts prevent a failed navigation from proceeding
            # into Copilot. These tasks have no battle or refill actions.
            progress['phase'] = 'navigation'
            launch_game(address)
            early_params = (json.loads((run / 'params.json').read_bytes())
                            if (run / 'params.json').exists() else {})
            if route.get('recover_zero_result') is True or early_params.get('recover_zero_result') is True:
                recovery_id = run_task(b'Custom', b'{"task_names":["ZootdRecoverZeroResult"]}')
                with mutex:
                    pending_two_star = any(
                        e['message'] == 20001 and e['details'].get('taskchain') == 'Custom'
                        and e['details'].get('taskid') == recovery_id
                        and e['details'].get('first') == ['ZootdRecoverZeroResult']
                        and e['details'].get('details', {}).get('task') == 'ZootdRecoverTwoStars'
                        and e['details']['details'].get('algorithm') == 'MatchTemplate'
                        and e['details']['details'].get('action') == 'Stop'
                        and e['details']['details'].get('result', {}).get('template') == 'StageDrops-Stars-2.png'
                        for e in records)
                if pending_two_star:
                    progress['phase'] = 'imperfect_result'
                    return 1
            run_task(b'StartUp', b'{"client_type":"Official","start_game_enabled":false}')
            run_task(b'Custom', b'{"task_names":["Home","Home@ReturnButtons"]}')
            check(home_observed.is_set())
            run_task(b'Custom', b'{"task_names":["Terminal-Entry"]}')
            navigate()
            if route.get('navigation_only'):
                progress['phase'] = 'navigation_complete'
                if route.get('check_saved_proxy'):
                    with mutex:
                        progress['navigation_events'] = len(records)
                    progress['phase'] = 'proxy_check'
                    run_task(b'Custom', b'{"task_names":["StageQueue@CheckPrts"]}')
                    progress['phase'] = 'proxy_complete'
                return 0
            if route.get('raid'):
                # Never enqueue a battle until this separate zero-battle task
                # has proved the requested panel and actual challenge mode.
                progress['phase'] = 'raid_preflight'
                with mutex:
                    first = len(records)
                preflight_id = run_task(b'Custom', b'{"task_names":["ZootdRaidPreflight"]}')
                with mutex:
                    confirmed = raid_preflight_complete(records[first:], task_id=preflight_id, code=route['code'])
                check(confirmed)
            if special_panel_observed:
                from .copilot_navigation import special_panel_execution_tasks
                overlay = run / 'special-panel-overlay/resource/tasks'
                overlay.mkdir(parents=True)
                (overlay / 'tasks.json').write_text(json.dumps(special_panel_execution_tasks(route)))
                check(lib.AsstLoadResource(str(overlay.parent.parent).encode()))
            params = (run / 'params.json').read_bytes()
            if json.loads(params).get('zootd_practice') is True:
                from .copilot_practice import practice_ready
                progress['phase'] = 'practice_preflight'
                with mutex:
                    first = len(records)
                practice_id = run_task(b'Custom', b'{"task_names":["ZootdPracticeReady"]}')
                with mutex:
                    check(practice_ready(records[first:], task_id=practice_id))
            progress['phase'] = 'execution'
            task_id = lib.AsstAppendTask(handle, b'Copilot', params)
            check(task_id)
            (run / 'task-id.json').write_text(json.dumps(task_id))
            if json.loads(params).get('abort_on_leak') is True and not route.get('raid'):
                from .copilot_leak_guard import LeakGuard, abort_tasks
                import numpy as np
                lib.AsstGetImageBgr.argtypes = [C.c_void_p, C.c_void_p, C.c_uint64]
                lib.AsstGetImageBgr.restype = C.c_uint64
                leak_guard = LeakGuard([root / path / 'resource' for path in resources], run, task_id)
                image_buffer = C.create_string_buffer(720 * 1280 * 3)
            check(lib.AsstStart(handle))
            while lib.AsstRunning(handle):
                if callback_failed.is_set():
                    raise RuntimeError('Callback recording failed')
                if leak_guard is not None and leak_guard.active:
                    # Passive cached image only: no competing ADB screenshots
                    # or touches while the native Copilot owns the controller.
                    size = lib.AsstGetImageBgr(handle, image_buffer, len(image_buffer))
                    if size == len(image_buffer):
                        image = np.frombuffer(image_buffer.raw, dtype=np.uint8).reshape(720, 1280, 3)
                        witness = leak_guard.inspect(image)
                        with mutex:
                            should_abort = witness is not None and leak_guard.active
                        if should_abort:
                            witness['requested_ns'] = time.monotonic_ns()
                            progress.update(phase='abort_cleanup', leak_abort=witness)
                            check(lib.AsstStop(handle))
                            deadline = time.monotonic() + 10
                            while True:
                                with mutex:
                                    stopped = any(e['message'] == 10004
                                                  and e['details'].get('taskchain') == 'Copilot'
                                                  and e['details'].get('taskid') == task_id
                                                  and e['details'].get('uuid') == witness['uuid']
                                                  and e['recorded_ns'] >= witness['requested_ns'] for e in records)
                                if stopped and not lib.AsstRunning(handle):
                                    break
                                check(time.monotonic() < deadline and not callback_failed.is_set())
                                time.sleep(.05)
                            intentional_stop_task_id = task_id
                            overlay = run / 'leak-abort-overlay/resource/tasks'
                            overlay.mkdir(parents=True)
                            (overlay / 'tasks.json').write_text(json.dumps(abort_tasks(route['code'])))
                            check(lib.AsstLoadResource(str(overlay.parent.parent).encode()))
                            witness['abort_task_id'] = run_task(
                                b'Custom', b'{"task_names":["ZootdLeakAbort"]}')
                            with mutex:
                                late_two_stars = any(e['message'] == 20001
                                    and e['details'].get('taskchain') == 'Custom'
                                    and e['details'].get('taskid') == witness['abort_task_id']
                                    and e['details'].get('uuid') == witness['uuid']
                                    and e['details'].get('first') == ['ZootdLeakAbort']
                                    and e['details'].get('details', {}).get('task') == 'ZootdAbortStars-2'
                                    and e['details'].get('details', {}).get('action') == 'Stop'
                                    and e['details'].get('details', {}).get('result', {}).get('template') == 'StageDrops-Stars-2.png'
                                    for e in records)
                            if late_two_stars:
                                progress['phase'] = 'imperfect_result'
                                return 1
                            progress['phase'] = 'battle_aborted'
                            return 0
                time.sleep(.1 if leak_guard is not None else .2)
            check(not callback_failed.is_set())
            if imperfect_result.is_set():
                progress['phase'] = 'imperfect_result'
                return 1
            if proof_context:
                # Only after battle: Stop overlays would otherwise prevent it.
                from .copilot_capability import safe_proxy_tasks
                overlay = run / 'proof-overlay/resource/tasks'
                overlay.mkdir(parents=True)
                (overlay / 'tasks.json').write_text(json.dumps(safe_proxy_tasks(proof_context['stage_code'])))
                check(lib.AsstLoadResource(str(run / 'proof-overlay').encode()))
                progress['phase'] = 'proxy_proof'
                home_observed.clear()
                map_observed.clear()
                run_task(b'Custom', b'{"task_names":["Home","Home@ReturnButtons"]}')
                check(home_observed.is_set())
                run_task(b'Custom', b'{"task_names":["Terminal-Entry"]}')
                navigate()
                run_task(b'Custom', b'{"task_names":["ZootdCopilotProofStage"]}')
                run_task(b'Custom', b'{"task_names":["StageQueue@CheckPrts"]}')
            return 0
        finally:
            lib.AsstStop(handle)
            try:
                shot = subprocess.run(['/usr/bin/adb', '-s', address, 'exec-out', 'screencap', '-p'],
                                      capture_output=True, timeout=10, check=True).stdout
                offset = shot.find(b'\x89PNG\r\n\x1a\n')
                if offset >= 0:
                    (run / 'navigation-final.png').write_bytes(shot[offset:])
            except (OSError, subprocess.SubprocessError):
                pass
            lib.AsstDestroy(handle)


def worker(root: Path, run: Path, address: str) -> int:
    progress = {'run_id': run.name, 'phase': 'runtime'}
    try:
        status = _worker(root, run, address, progress)
    except KeyboardInterrupt:
        status = 130
    except Exception:
        status = 1
    # Only safe enum values, never exception strings containing device/account data.
    progress['exit_code'] = status
    with (run / 'worker-result.json').open('x') as output:
        json.dump(progress, output)
    return status


if __name__ == '__main__':
    raise SystemExit(worker(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]))
