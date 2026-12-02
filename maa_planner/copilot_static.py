"""Static game identities, independently sourced from player progression."""
from __future__ import annotations

import re
import time
import urllib.request
from pathlib import Path

from .copilot_matcher import OperatorCatalog, OperatorIdentity
from .prts import PrtsError, decode, require, _NoRedirect
from .util import atomic_write_bytes, atomic_write_json, sha256_bytes

REPOSITORY = 'Kengxxiao/ArknightsGameData'
BASE = f'https://raw.githubusercontent.com/{REPOSITORY}/master/zh_CN/gamedata/excel/'
# Native Copilot ABI / BattleQuickFormationModule templates. Game display order
# is a different namespace: e.g. Logos D has charEquipOrder=3, native module=4.
MAA_MODULE_TYPES = {'X': 1, 'Y': 2, 'A': 3, 'D': 4, 'B': 5}


def build_catalog(chars: dict, equips: dict, battle: dict) -> OperatorCatalog:
    identities = []
    for key, row in chars.items():
        if not key.startswith('char_') or key not in battle['chars'] or battle['chars'][key]['name'] != row['name']:
            continue
        skills = {i: s['skillId'] for i, s in enumerate(row['skills'], 1)}
        modules = {}
        for module in equips['charEquip'].get(key, []):
            entry = equips['equipDict'][module]
            index = MAA_MODULE_TYPES.get(entry.get('typeName2'))
            # Unknown future types remain unmapped; only that requirement loses
            # support, rather than rejecting unrelated operators in the table.
            if index is not None:
                require(index not in modules, 'Ambiguous native module type.')
                modules[index] = module
        identities.append(OperatorIdentity(key, row['name'], skills, modules, has_no_skills=not row['skills']))
    return OperatorCatalog(identities)


def _cached_table(cache_dir: Path, name: str, url: str) -> tuple[bytes, dict] | None:
    path = cache_dir / name
    meta_path = cache_dir / (name + '.source.json')
    if not (path.exists() and meta_path.exists()):
        return None
    try:
        meta = decode(meta_path.read_bytes())
        raw = path.read_bytes()
        if (isinstance(meta, dict) and meta.get('url') == url
                and len(raw) <= 64 * 1024 * 1024
                and meta.get('sha256') == sha256_bytes(raw)):
            return raw, {'url': url, 'sha256': meta['sha256'], 'cached': True}
    except (OSError, PrtsError, TypeError, ValueError):
        return None
    return None


def fetch_catalog(battle: dict, *, cache_dir: Path | None = None,
                  revision: str | None = None, opener=None) -> tuple[OperatorCatalog, dict]:
    if revision is not None:
        require(isinstance(revision, str) and re.fullmatch('[0-9a-f]{40}', revision),
                'Invalid static table revision.')
        base = f'https://raw.githubusercontent.com/{REPOSITORY}/{revision}/zh_CN/gamedata/excel/'
    else:
        base = BASE
    data, evidence = [], {}
    http = opener or urllib.request.build_opener(_NoRedirect())
    for name in ('character_table.json', 'uniequip_table.json'):
        url = base + name
        cached = _cached_table(cache_dir, name, url) if (cache_dir is not None and revision is not None) else None
        if cached is not None:
            raw, info = cached
            data.append(decode(raw))
            evidence[name] = info
            continue
        with http.open(url, timeout=30) as response:
            raw = response.read(64 * 1024 * 1024 + 1)
        require(len(raw) <= 64 * 1024 * 1024, 'Static table too large.')
        parsed = decode(raw)
        digest = sha256_bytes(raw)
        if cache_dir is not None and revision is not None:
            atomic_write_bytes(cache_dir / name, raw, mode=0o600)
            atomic_write_json(cache_dir / (name + '.source.json'),
                              {'url': url, 'sha256': digest, 'fetched_at': time.time()}, mode=0o600)
        data.append(parsed)
        evidence[name] = {'url': url, 'sha256': digest}
    return build_catalog(*data, battle), evidence
