import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.environ.get('ORCH_TEST_PLUGIN_PARENT', str(ROOT.parent)))
from orchestrate.dashboard import _aggregate as agg, plugin_api


class ConfigSaveTarget(unittest.TestCase):
    def test_mismatched_splice_refuses_before_backup_or_write(self):
        for altered in (False, 1, 1.0):
            with self.subTest(altered=altered), tempfile.TemporaryDirectory() as home:
                path = Path(home) / 'config.yaml'
                doc = {
                    'plugins': {'entries': {'orchestrate': {'marker': [True]}}},
                    'delegation': {'backends': {'orchestrate': {'aliases': [
                        dict(name='sol', provider='openai-codex', model='gpt-6.2-sol', reasoning_effort='medium'),
                    ]}}},
                }
                path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding='utf-8')
                before = path.read_bytes()
                doc['delegation']['backends']['orchestrate']['aliases'][0]['reasoning_effort'] = 'high'
                doc['plugins']['entries']['orchestrate']['marker'] = [altered]
                with (patch.object(agg, '_config_path', return_value=path),
                      patch.object(agg, '_splice_orchestrate_block', return_value=yaml.safe_dump(doc)),
                      patch.object(agg, '_backup_config') as backup):
                    result = plugin_api.set_setting(dict(key='alias_thinking', value=dict(alias='sol', thinking='high')))
                self.assertFalse(result.get('ok'), result)
                self.assertIn('splice did not match', result['error'])
                self.assertEqual(path.read_bytes(), before)
                backup.assert_not_called()

    def test_non_target_yaml_values_allow_unchanged_and_refuse_mismatches(self):
        cases = (
            ('!!pairs [{value: true}]', '!!pairs [{value: 1}]'),
            ('!!pairs [{value: true}]', '!!omap [{value: true}]'),
            ('[&shared [true], *shared]', '[[true], [true]]'),
            ('!!omap [{value: true}]', '!!omap [{value: 1}]'),
            ('.nan', '0.0'),
            ('{.nan: true}', '{.nan: 1}'),
            ('!!set {.nan: null}', '!!set {0.0: null}'),
            ('&self [*self, true]', '&self [*self, 1]'),
            ('[&shared [true], *shared, *shared]', '[&shared [1], *shared, *shared]'),
        )
        for original, changed in cases:
            with self.subTest(original=original), tempfile.TemporaryDirectory() as home:
                path = Path(home) / 'config.yaml'
                raw = f'plugins: {{marker: {original}}}\n' + (
                    'delegation:\n  backends:\n    orchestrate:\n      aliases:\n'
                    '      - {name: sol, provider: openai-codex, model: gpt-6.2-sol, reasoning_effort: medium}\n'
                )
                path.write_text(raw, encoding='utf-8')
                before = path.read_bytes()
                request = dict(key='alias_thinking', value=dict(alias='sol', thinking='high'))
                altered = raw.replace(f'marker: {original}', f'marker: {changed}').replace(
                    'reasoning_effort: medium', 'reasoning_effort: high')
                with patch.object(agg, '_config_path', return_value=path):
                    with (patch.object(agg, '_splice_orchestrate_block', return_value=altered),
                          patch.object(agg, '_backup_config') as backup):
                        result = plugin_api.set_setting(request)
                    self.assertFalse(result.get('ok'), result)
                    self.assertIn('splice did not match', result['error'])
                    self.assertEqual(path.read_bytes(), before)
                    backup.assert_not_called()
                    result = plugin_api.set_setting(request)
                self.assertTrue(result.get('ok'), result)
                self.assertIn(f'plugins: {{marker: {original}}}', path.read_text(encoding='utf-8'))
                self.assertIn('reasoning_effort: high', path.read_text(encoding='utf-8'))

    def test_table_saves_only_to_delegation_block(self):
        for plugin_first in (True, False):
            with self.subTest(plugin_first=plugin_first), tempfile.TemporaryDirectory() as home:
                path = Path(home) / 'config.yaml'
                plugin = {'plugins': {'entries': {'orchestrate': {'marker': 'untouched'}}}}
                aliases = [
                    dict(name='sol', provider='openai-codex', model='gpt-6.2-sol', reasoning_effort='medium'),
                    dict(name='worker', provider='commandcode', model='fixture/worker'),
                ]
                backends = {'orchestrate': {'aliases': aliases}, 'other': {'marker': 'untouched'}}
                routing = {'delegation': {'backend': 'orchestrate', 'backends': backends}}
                doc = {**plugin, **routing} if plugin_first else {**routing, **plugin}
                path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding='utf-8')
                with patch.object(agg, '_config_path', return_value=path):
                    result = plugin_api.set_setting(dict(key='alias_thinking', value=dict(alias='sol', thinking='high')))
                    self.assertTrue(result.get('ok'), result)
                    persisted = yaml.safe_load(path.read_bytes())
                    self.assertEqual(persisted['plugins'], plugin['plugins'])
                    self.assertEqual(persisted['delegation']['backends']['other'], backends['other'])
                    block = persisted['delegation']['backends']['orchestrate']
                    self.assertEqual(block['aliases'][0]['reasoning_effort'], 'high')
                    with patch.object(agg, '_load_raw_config', return_value=persisted):
                        self.assertEqual(next(row for row in agg.read_settings()['aliases'] if row['name'] == 'sol')['thinking'], 'high')
                    result = plugin_api.set_setting(dict(key='route_disable', value=dict(alias='sol', disabled=True)))
                    self.assertTrue(result.get('ok'), result)
                    persisted = yaml.safe_load(path.read_bytes())
                    self.assertEqual(persisted['plugins'], plugin['plugins'])
                    self.assertIn('sol', persisted['delegation']['backends']['orchestrate']['disabled_aliases'])
