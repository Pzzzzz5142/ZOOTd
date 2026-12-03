"""Game-owned stage/zone identities; disposable, revision-bound data under var/."""
from __future__ import annotations

import re
import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .prts import StageCatalog, PrtsError, decode, require, text, _NoRedirect
from .util import atomic_write_json, canonical_json, sha256_bytes

TABLES = ('stage_table', 'zone_table', 'activity_table', 'retro_table')
REPOSITORY = 'Kengxxiao/ArknightsGameData'
MAX_AGE = 6 * 3600
RESOURCE_LAYERS = ('var/data', 'var/data/MaaResource', 'var/data/cache')
REVISION_URL = f'https://api.github.com/repos/{REPOSITORY}/commits/master'


def _git_revision():
    """Resolve the same public branch without the GitHub REST rate bucket."""
    try:
        result = subprocess.run(['git', 'ls-remote', f'https://github.com/{REPOSITORY}.git',
                                 'refs/heads/master'], check=True, capture_output=True,
                                text=True, timeout=40)
    except (OSError, subprocess.SubprocessError):
        raise PrtsError('navigation_data', 'Cannot resolve current game data revision via Git.') from None
    match = re.fullmatch(r'([0-9a-f]{40})\trefs/heads/master\n?', result.stdout)
    require(match is not None, 'Invalid public game branch identity.')
    return {'sha': match.group(1)}


def compact_code(value: str) -> str:
    return re.sub(r'[\s\-]+', '', value).casefold()


def _request(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'ZOOTd-navigation/1'})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=40) as response:
            raw = response.read(64 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        # Only the exact public revision endpoint may change transport. A table
        # failure, generic 403, or authorization failure must not gain fallback.
        limited = exc.code == 429 or exc.code == 403 and exc.headers.get('X-RateLimit-Remaining') == '0'
        exc.close()
        if url == REVISION_URL and limited:
            return _git_revision()
        raise PrtsError('navigation_data', 'Cannot refresh game navigation data.') from None
    except OSError:
        raise PrtsError('navigation_data', 'Cannot refresh game navigation data.') from None
    require(len(raw) <= 64 * 1024 * 1024, 'Game table too large.')
    return decode(raw)


def load_tables(root: Path, *, refresh=False, now=None, offline=False):
    now = time.time() if now is None else now
    cache = root / 'var/cache/copilot-navigation/catalog.json'
    verified = None
    if cache.exists() and not refresh:
        try:
            saved = decode(cache.read_bytes())
            if (saved['schema'] == 1 and now >= saved['fetched_at']
                    and re.fullmatch('[0-9a-f]{40}', saved['revision'])
                    and isinstance(saved['tables'], dict) and set(saved['tables']) == set(TABLES)
                    and saved['sha256'] == sha256_bytes(canonical_json(saved['tables']))):
                verified = saved
                if now - saved['fetched_at'] < MAX_AGE:
                    return saved['tables'], {k: saved[k] for k in ('revision', 'fetched_at', 'sha256')}
        except (KeyError, TypeError, OSError, PrtsError):
            pass
    if offline:
        raise PrtsError('navigation_data', 'No fresh verified navigation catalog in cache.')
    revision = _request(REVISION_URL).get('sha')
    require(isinstance(revision, str) and re.fullmatch('[0-9a-f]{40}', revision),
            'Invalid game data revision.')
    # These Git URLs address immutable content. Once the current upstream
    # revision is confirmed, a verified copy need not download four tables.
    if verified is not None and verified['revision'] == revision:
        tables = verified['tables']
    else:
        tables = {name: _request(f'https://raw.githubusercontent.com/{REPOSITORY}/{revision}/'
                                f'zh_CN/gamedata/excel/{name}.json') for name in TABLES}
    for name, data in tables.items():
        require(isinstance(data, dict), f'Invalid {name}.')
    evidence = {'revision': revision, 'fetched_at': now,
                'sha256': sha256_bytes(canonical_json(tables))}
    atomic_write_json(cache, {'schema': 1, **evidence, 'tables': tables}, mode=0o600)
    return tables, evidence


def title_text(value):
    value = re.sub(r'[\s·•・.\-]+', '', value)
    return re.sub(r'^复刻[:：]?|[:：]?复刻$', '', value)


def activity_labels(name, all_names):
    normalized = title_text(name)
    labels = [normalized]
    # Stylized title OCR sometimes loses the leading glyph. Accept a suffix
    # only when it still identifies a unique activity in the whole snapshot;
    # the target detail panel is verified independently before any battle.
    suffix = normalized[1:]
    if len(suffix) >= 4 and not any(suffix in other and other != normalized for other in all_names):
        labels.append(suffix)
    return labels


def native_navigation_stages(root: Path) -> set[str]:
    """MaaCore merges task *names* recursively in each loaded resource/tasks layer.

    In particular, current SideStory tasks can exist only in the sealed API
    hot-update tasks/tasks.json. The drop catalog and Tile data are not tasks.
    """
    codes = set()
    for layer in RESOURCE_LAYERS:
        directory = root / layer / 'resource/tasks'
        for path in directory.rglob('*.json'):
            tasks = json.loads(path.read_bytes())
            if not isinstance(tasks, dict):
                raise ValueError(f'Invalid MAA task file: {path}')
            codes.update(name for name in tasks if re.fullmatch(r'[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+', name))
    return codes


class NavigationCatalog(StageCatalog):
    """Playable identities scoped to one explicitly selected difficulty."""

    def __init__(self, tables, installed, tiles, *, now=None, evidence=None, raid=False, native_stages=()):
        now = time.time() if now is None else now
        self.raid = raid
        self.evidence = evidence or {}
        self.routes = {}
        self.copilot_aliases = {}
        game, zones, activities, retro = (tables[t] for t in TABLES)
        all_names = {title_text(a['name']) for group in (activities['basicInfo'], retro['retroActList'])
                     for a in group.values() if text(a.get('name'))}
        require(isinstance(tiles, dict), 'Invalid installed tile overview.')
        tile_index = {}
        for tile in tiles.values():
            if isinstance(tile, dict):
                key = (tile.get('code'), tile.get('stageId'), str(tile.get('levelId', '')).casefold())
                tile_index.setdefault(key, []).append(tile)
        installed_ids = {}
        for row in installed:
            installed_ids.setdefault(row.get('code'), set()).add(row.get('stageId'))
        rows = []
        bindings = []
        # Retros have their own zone IDs. They supersede expired original event
        # records, but never a currently open event with the same stage ID.
        stages = dict(retro['stageList'])
        for sid, stage in game['stages'].items():
            aid = activities['zoneToActivity'].get(stage['zoneId'])
            act = activities['basicInfo'].get(aid, {})
            if sid not in stages or act.get('startTime', 0) <= now < act.get('endTime', 0):
                stages[sid] = stage
        for sid, stage in stages.items():
            if (stage.get('difficulty') != ('FOUR_STAR' if raid else 'NORMAL')
                    or not text(stage.get('levelId'))
                    or not text(stage.get('code'))
                    or stage.get('diffGroup') not in ('NONE', 'NORMAL', None)):
                continue
            query_id = sid
            # Bind only game-owned challenge records to their normal PRTS
            # search identity. A suffix or shared code alone is insufficient.
            normal_id = sid.removesuffix('#f#') if raid else sid
            normal = stages.get(normal_id, {})
            challenge = stages.get(normal_id + '#f#', {})
            has_raid = (normal.get('difficulty') == 'NORMAL'
                        and challenge.get('difficulty') == 'FOUR_STAR'
                        and all(normal.get(k) == challenge.get(k)
                                for k in ('code', 'zoneId', 'levelId', 'diffGroup')))
            if raid:
                if normal_id == sid or not has_raid:
                    continue
                query_id = normal_id
            zone_id = stage['zoneId']
            zone = zones['zones'].get(zone_id, {})
            rid = retro['zoneToRetro'].get(zone_id)
            aid = activities['zoneToActivity'].get(zone_id)
            kind = zone.get('type')
            window = None
            if rid:
                act = retro['retroActList'][rid]
                route_kind = 'archive'
                available = now >= act['startTime']
                activity = act['name']
                instance = rid
            elif aid:
                act = activities['basicInfo'][aid]
                route_kind = 'activity'
                window = zones.get('zoneValidInfo', {}).get(zone_id, {})
                start = max(act['startTime'], window.get('startTs', act['startTime']))
                end = min(act['endTime'], window.get('endTs', act['endTime']))
                window = {'start': start, 'end': end}
                available = start <= now < end
                activity = act['name']
                instance = aid
            elif kind in ('MAINLINE', 'WEEKLY'):
                route_kind = 'main' if kind == 'MAINLINE' else 'supplies'
                available = True
                activity = ''
                instance = zone_id
            else:
                continue
            code = stage['code']
            chapter_match = re.search(r'(?:main_|EPISODE\s*)(\d+)',
                                      str(zone.get('zoneNameThird', '')) + ' ' + zone_id)
            if kind in ('MAINLINE', 'MAINLINE_ACTIVITY', 'MAINLINE_RETRO') or (rid and act.get('type') == 'MAINLINE'):
                route_kind = 'main'
            # Use existing farm identity only with an exact ID/code binding.
            ids = installed_ids.get(code, set()) & {sid, sid + '_perm'}
            canonical = sid + '_perm' if rid and sid + '_perm' in ids else sid
            if has_raid and not raid:
                # PRTS lists both-mode scripts authored with the challenge Tile
                # ID. This content-only alias must never authorize raid input
                # in the ordinary navigation CLI; execution still filters
                # difficulty and binds the exact authorized Tile afterwards.
                self.copilot_aliases.setdefault((sid + '#f#').casefold(), set()).add(canonical)
            cost = stage.get('apCost')
            require(type(cost) is int and 0 <= cost <= 999, 'Invalid game stage cost.')
            if aid:
                extra = activities.get('activity', {}).get(act.get('type'), {}).get(aid, {})
                first = extra.get('stageAdditionDataMap', {}).get(sid, {}).get('firstCost', cost)
                require(type(first) is int and 0 <= first <= 999, 'Invalid first-clear stage cost.')
                cost = max(cost, first)
            tile_matches = tile_index.get((code, sid, stage['levelId'].casefold()), [])
            names = list(dict.fromkeys(zone[f].strip() for f in
                         ('zoneNameSecond', 'zoneNameFirst', 'zoneNameTitleCurrent', 'zoneNameTitleUnCurrent')
                         if text(zone.get(f))))
            unlock_texts = []
            if aid:
                extra = activities.get('activity', {}).get(act.get('type'), {}).get(aid, {})
                to_visit, seen = [sid], set()
                while to_visit:
                    prerequisite = to_visit.pop()
                    if prerequisite in seen:
                        continue
                    seen.add(prerequisite)
                    toast = extra.get('stageUnlockToastMap', {}).get(prerequisite, {}).get('unlockToast')
                    if text(toast):
                        unlock_texts.append(toast)
                    previous = game['stages'].get(prerequisite, {})
                    to_visit.extend(c['stageId'] for c in previous.get('unlockCondition', [])
                                    if isinstance(c, dict) and text(c.get('stageId')))
            # Bundled MAA SideStory tasks target the live terminal banner,
            # not Archive, so retro routes stay on data-driven navigation
            # even when a legacy stage task remains installed.
            self.routes[canonical] = {
                'provider': 'maa' if route_kind != 'archive' and code in native_stages else 'custom',
                'kind': route_kind, 'stage_id': canonical, 'battle_id': sid, 'code': code,
                'activity': activity, 'activity_labels': activity_labels(activity, all_names),
                'activity_id': instance, 'zone_id': zone_id,
                'zone_names': names, 'available': available, 'window': window,
                'ap_cost': cost, 'tile_available': len(tile_matches) == 1,
                'locked_texts': list(dict.fromkeys(unlock_texts)),
                'chapter': int(chapter_match[1]) if chapter_match else None,
                'select_normal': stage.get('diffGroup') == 'NORMAL',
                'raid': raid, 'has_raid': has_raid,
            }
            rows.append({'stageId': canonical, 'code': code, 'levelId': stage['levelId']})
            bindings.append((canonical, query_id))
        if not rows:
            raise PrtsError('stage_identity', 'No playable stages for the requested difficulty.')
        super().__init__(rows)
        for canonical, sid in bindings:
            self.aliases.setdefault(sid.casefold(), set()).add(canonical)
            self.query_ids[canonical] = sid
        self.short_codes = {}
        for stage, route in self.routes.items():
            self.short_codes.setdefault(compact_code(route['code']), set()).add(stage)

    def resolve(self, value):
        if text(value):
            matches = self.aliases.get(value.strip().casefold())
            if matches is None:
                matches = self.short_codes.get(compact_code(value), set())
            if len(matches) == 1:
                return next(iter(matches))
        mode = 'raid' if self.raid else 'normal'
        raise PrtsError('stage_identity', f'Unknown or ambiguous {mode} stage; specify its stageId.')

    def route(self, stage, *, require_tiles=False):
        result = dict(self.routes[self.resolve(stage)])
        if not result['available']:
            raise PrtsError('stage_unavailable', 'Stage or event zone is outside its opening window.')
        if require_tiles and not result['tile_available']:
            raise PrtsError('stage_map_missing', 'Installed MAA battle map is missing; update the runtime before execution.')
        return result

    def resolve_copilot(self, value):
        key = value.strip().casefold() if text(value) else ''
        matches = self.copilot_aliases.get(key, set()) | self.aliases.get(key, set())
        if matches:
            if len(matches) != 1:
                raise PrtsError('stage_identity', 'Ambiguous copilot stage identity.')
            return next(iter(matches))
        return self.resolve(value)


def load_navigation(root: Path, *, refresh=False, raid=False, offline=False, now=None, native_stages=None):
    tables, evidence = load_tables(root, refresh=refresh, offline=offline)
    # Match the isolated worker's AsstLoadResource order. New event maps may
    # exist only in the promoted MaaResource overlay, while stable Core's
    # bundled overview still predates the event.
    resources = [root / directory / 'resource' for directory in RESOURCE_LAYERS]
    selected = {}
    for relative in ('stages.json', 'Arknights-Tile-Pos/overview.json'):
        for resource in resources:
            path = resource / relative
            if path.is_file():
                selected[relative] = path
    require(len(selected) == 2, 'Installed stage or tile overview is missing.')
    raw = {name: path.read_bytes() for name, path in selected.items()}
    installed = decode(raw['stages.json'])
    require(isinstance(installed, list) and all(isinstance(row, dict) for row in installed),
            'Invalid installed stages.')
    tiles = decode(raw['Arknights-Tile-Pos/overview.json'])
    evidence = {**evidence, 'installed_resources': {
        name: {'path': str(selected[name]), 'sha256': sha256_bytes(content)}
        for name, content in raw.items()}}
    if native_stages is None:
        native_stages = native_navigation_stages(root)
    return NavigationCatalog(tables, installed, tiles, now=now, evidence=evidence, raid=raid,
                             native_stages=native_stages)
