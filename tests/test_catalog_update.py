import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import catalog_sources as catalogs
import source_health
import update_names as u


class CatalogUpdate(unittest.TestCase):
    def test_broken_gear_does_not_drop_other_tables_or_skills(self):
        class Fake:
            def get(self, url, source):
                if url.endswith('global'):
                    return (b'WH.setPageData("url.dataPageVersions",{"gear-planner":74,"achievements":12,"petspecies":17});'
                            b'WH.setPageData("wow.currency.namesAndIcons",{"9":{"id":9,"name":"Coin"}});'
                            b'WH.setPageData("wow.skill.names",{"171":"Alchemy"});')
                if 'gear-planner' in url:
                    raise OSError('unavailable')
                if url.endswith('achievements?dv=12'):
                    return b'var _ = g_achievements;\n_[9]={"id":9,"name":"Victory"};'
                if url.endswith('petspecies?dv=17'):
                    return b'var g_battlepets = {}; g_battlepets[2671]={"species":39,"name":"Mechanical Squirrel"};'
                raise AssertionError(url)
        rows = []
        parts, _ = catalogs.bulk(Fake(), rows)
        primary, conflicts = u.combine_primary(parts)
        self.assertEqual(conflicts, [])
        self.assertEqual(primary['names'], {'achievement': {9:'Victory'}, 'currency': {9:'Coin'},
                                            'profession': {171:'Alchemy'}, 'companion': {39:'Mechanical Squirrel'}})
        self.assertTrue(any('gear-planner' in r['source'] and r['status']=='skipped' for r in rows))

    def test_live_package_requests_ignore_archived_versions_even_on_retry(self):
        data = catalogs.DATA
        for versions in ({'mount': 11, 'item-bonuses': 20, 'gear-planner': 77}, None,
                         {'mount': False, 'item-bonuses': '19', 'gear-planner': 0}):
            with self.subTest(versions=versions), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for directory, entries in [
                    ('wowhead-sources', [('mounts', 'mount', 10), ('bonuses', 'item-bonuses', 19)]),
                    ('random-affix-sources', [('randomEnchant', 'gear-planner', 59)])
                ]:
                    path = root / 'data' / directory
                    path.mkdir(parents=True)
                    (path / 'manifest.json').write_text(json.dumps({'files': [
                        dict(parser=parser, url=f'{data}{key}?dv={old}&db=1')
                        for parser, key, old in entries]}))
                calls, outcomes = [], []
                class Fake:
                    def get(self, url, source):
                        calls.append(url)
                        if url == data + 'global' and versions is not None:
                            return ('WH.setPageData("url.dataPageVersions",' + json.dumps(versions) + ');').encode()
                        raise OSError('unavailable')
                fetcher = Fake()
                parts, published = catalogs.bulk(fetcher, outcomes)
                u.wowhead(fetcher, u.empty(), root, outcomes, parts, published)
                self.assertEqual(calls.count(data + 'global'), 1)
                for key, count in [('mount', 1), ('item-bonuses', 1), ('gear-planner', 2)]:
                    dv = (versions or {}).get(key)
                    expected = data + key + (f'?dv={dv}' if type(dv) is int and dv > 0 else '')
                    self.assertEqual([url for url in calls if url.split('?')[0] == data + key],
                                     [expected] * count)

    def test_shared_cutoff_and_restart_with_overlapping_ids(self):
        class Fake:
            def get(self, url, source):
                kind = url.split('/')[-2]
                key = int(url.split('/')[-1].split('?')[0])
                calls.append((kind,key))
                return json.dumps({'name':kind.title() + str(key)}).encode()
        current = u.named('quest', {8:'Prior quest'})
        primary = u.named('item', {10:'Bulk name'})
        maps = {'item':{7,10}, 'spell':{7}, 'achievement':{7}, 'currency':{7}, 'profession':{11}}
        extra = [('other',u.named('spell',{7:'Fallback'}))]
        rows, calls = [], []
        with patch.object(u, 'TOOLTIP_WORKERS', 1), patch.object(u.time, 'monotonic', lambda: len(calls)):
            updated, pending = u.tooltip_scan(Fake(),current,primary,extra,rows,maps,[('quest',8)],2,0)
            self.assertEqual(calls,[('achievement',7),('currency',7)])
            self.assertEqual(pending,[('item',7),('spell',7),('quest',8)])
            merged, _ = u.name_data.merge(current, updated, extra)
            self.assertEqual(merged['names']['spell'][7], 'Fallback')
            self.assertTrue(any(r.get('missing_ids') == [11] for r in rows))
            with tempfile.TemporaryDirectory() as td:
                path = Path(td)/'pending.json'
                path.write_text(json.dumps(pending))
                queue = u.read_progress(path)
                path.write_text('[1,2]')
                self.assertEqual(u.read_progress(path),[('quest',1),('quest',2)])
            calls.clear()
            refreshed, remaining = u.tooltip_scan(Fake(),merged,primary,extra,[],maps,queue,interval=0)
            self.assertEqual(calls[:3],[('item',7),('spell',7),('quest',8)])
            self.assertEqual(remaining,[])
            self.assertEqual(refreshed['names']['spell'][7],'Spell7')
            self.assertNotIn(('item',10),calls)

    def test_listed_404_is_checked_again_and_a_returning_name_wins(self):
        current = u.named('item', {7: 'Fallback'})
        expected = {('item', 7)}
        calls = []
        class Fake:
            def get(self, url, source):
                calls.append(url)
                if len(calls) == 1:
                    raise HTTPError(url, 404, 'Not Found', {}, None)
                return b'{"name":"Wowhead name"}'
        rows = []
        first, queue = u.tooltip_scan(Fake(), current, u.empty(), [], rows, {}, interval=0, expected_404=expected)
        self.assertEqual(queue, [])
        self.assertFalse(source_health.problems(rows))
        self.assertEqual(rows[0]['status'], 'expected-404')
        self.assertEqual([rows[-1][k] for k in ('requested','parsed','expected_404','failed')], [1,0,1,0])
        self.assertEqual(u.name_data.merge(current, first, [])[0], current)
        second, queue = u.tooltip_scan(Fake(), current, u.empty(), [], [], {}, queue, interval=0, expected_404=expected)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(u.name_data.merge(current, second, [])[0]['names']['item'][7], 'Wowhead name')

    def test_list_does_not_hide_other_types_errors_or_unrequested_ids(self):
        expected = {('item', 7)}
        class Fake:
            def get(self, url, source):
                if '/spell/' in url:
                    raise HTTPError(url, 404, 'Not Found', {}, None)
                raise TimeoutError('timed out')
        for deadline in (None, 0):
            rows = []
            _, queue = u.tooltip_scan(Fake(), u.empty(), u.empty(), [], rows, {'spell': [7]},
                                      interval=0, expected_404=expected, deadline=deadline)
            self.assertCountEqual(queue, [('item', 7), ('spell', 7)])
            self.assertTrue(source_health.problems(rows))
            scans = [r for r in rows if 'total' in r]
            self.assertTrue(all(r['status'] == 'partial' and r['expected_404'] == 0 for r in scans))
            field = 'failed' if deadline is None else 'not_requested'
            self.assertEqual(sum(r[field] for r in scans), 2)
