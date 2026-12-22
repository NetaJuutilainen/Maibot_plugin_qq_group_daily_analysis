"""Run with python -m unittest discover -s tests; no bot/LLM/network startup."""
import asyncio
from datetime import datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import unittest

import sys

root = Path(__file__).resolve().parents[1]
spec = spec_from_file_location('daily_analysis_messages', root / 'plugin.py', submodule_search_locations=[str(root)])
module = module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
NOW = datetime(2026, 10, 21, 21, 0).timestamp()
DAY = '2026-10-21'


def message(uid, text, nickname, group_id='group-1', session_id='group-session'):
    return {'session_id': session_id, 'timestamp': NOW - 60,
            'message_info': {'user_info': {'user_id': uid, 'user_nickname': nickname},
                             'group_info': {'group_id': group_id, 'group_name': f'Test {group_id}'},
                             'additional_config': {'self_id': 'bot-1'}},
            'processed_plain_text': text, 'raw_message': [{'type': 'text', 'data': text}]}


class BotMessagesTest(unittest.IsolatedAsyncioTestCase):
    def plugin(self, enabled=False):
        p = module.GroupDailyAnalysisPlugin()
        p._plugin_config_instance = module.DailyAnalysisConfig()
        p._plugin_config_instance.analysis.include_bot_messages = enabled
        p._stats = {'chats': {}}
        p._dirty = False
        p._ctx = SimpleNamespace(logger=Mock(), call_capability=AsyncMock())
        return p

    async def test_disabled_by_default_and_receive_hook_respects_toggle(self):
        self.assertFalse(module.AnalysisConfig().include_bot_messages)
        p = self.plugin()
        own = message('bot-1', '机器人也说了一句足够长的话，用于日报采样。', 'Test bot')
        with patch.object(p, '_whitelist_ids', return_value=None):
            await p.collect(message=own)
            self.assertEqual(p._stats['chats'], {})
            p._cfg().analysis.include_bot_messages = True
            await p.collect(message=own)
        bucket = p._stats['chats']['group-session']['days'][DAY]
        self.assertEqual(bucket['users']['bot-1']['msg'], 1)
        self.assertEqual(bucket['sample'][0]['n'], 'Test bot')

    async def test_rebuild_toggle_covers_stats_samples_and_quotes_without_double_counting(self):
        bot = message('bot-1', '这是一段足够长的机器人回复，应该出现在日报的候选内容里。', 'Test bot')
        human = message('human-1', '这是一段来自群友的消息，也应该保留在日报分析中。', 'Test human')
        p = self.plugin()
        async def fetch(capability, **kwargs):
            self.assertEqual(capability, 'message.get_by_time_in_chat')
            self.assertTrue(kwargs['filter_command'])
            self.assertEqual(kwargs['end_time'] - kwargs['start_time'], 24 * 3600)
            rows = [human] if kwargs['filter_mai'] else [human, bot]
            return {'success': True, 'messages': rows}
        p.ctx.call_capability.side_effect = fetch
        with patch.object(module.time, 'time', return_value=NOW):
            await p._rebuild_day_from_db('group-session', DAY)
            data = p._stats['chats']['group-session']['days'][DAY]
            self.assertEqual(set(data['users']), {'human-1'})
            p._cfg().analysis.include_bot_messages = True
            for _ in range(2):
                await p._rebuild_day_from_db('group-session', DAY)
                data = p._stats['chats']['group-session']['days'][DAY]
                self.assertEqual(data['total'], 2)
                self.assertEqual(sum(data['hours']), 2)
                self.assertEqual(set(data['users']), {'human-1', 'bot-1'})
                self.assertEqual({s['u'] for s in data['sample']}, {'human-1', 'bot-1'})
                self.assertIn('Test bot', {q['u'] for q in data['quotes']})
            p._cfg().analysis.include_bot_messages = False
            await p._rebuild_day_from_db('group-session', DAY)
            self.assertNotIn('bot-1', p._stats['chats']['group-session']['days'][DAY]['users'])

    async def test_rebuild_drops_notify_messages(self):
        """戳一戳/撤回/禁言/贴表情等通知：不进总数、不进用户、不进采样与金句。"""
        poke = message('u1', '小明 发起了戳一戳 -> 小红', '小明')
        poke['is_notify'] = True
        recall = message('u2', '小红 撤回了一条消息，这段文字足够长，以前可能被当成金句候选。', '小红')
        recall['message_info']['is_notify'] = True
        human = message('human-1', '一段正常的群聊消息，应该保留在日报统计里。', '群友')
        p = self.plugin()
        p.ctx.call_capability.return_value = [human, poke, recall]
        await p._rebuild_day_from_db('group-session', DAY)
        data = p._stats['chats']['group-session']['days'][DAY]
        self.assertEqual(data['total'], 1)
        self.assertEqual(sum(data['hours']), 1)
        self.assertEqual(set(data['users']), {'human-1'})
        self.assertEqual({s['u'] for s in data['sample']}, {'human-1'})
        self.assertFalse(any('戳一戳' in q['t'] or '撤回' in q['t'] for q in data['quotes']))

    async def test_list_envelope_and_failed_fetch_preserve_data(self):
        p = self.plugin(True)
        p.ctx.call_capability.return_value = [message('bot-1', 'Bot reply.', 'Test bot')]
        await p._rebuild_day_from_db('group-session', DAY)
        before = p._stats['chats']['group-session']['days'][DAY]
        self.assertEqual(before['total'], 1)
        p.ctx.call_capability.side_effect = RuntimeError('test fetch failure')
        await p._rebuild_day_from_db('group-session', DAY)
        self.assertIs(before, p._stats['chats']['group-session']['days'][DAY])
        p.ctx.call_capability.side_effect = None
        p.ctx.call_capability.return_value = []
        await p._rebuild_day_from_db('group-session', DAY)
        self.assertIs(before, p._stats['chats']['group-session']['days'][DAY])

    def test_per_group_override_tristate_parsing_and_fallback(self):
        p = self.plugin(enabled=False)
        p._cfg().analysis.include_bot_messages_by_group = '\n'.join([
            '# 注释行应被忽略',
            'g-cn=开',
            'g-cn2：开启',
            'g-on:on',
            'g-true true',
            'g-1\t1',
            'g-off=关',
            'g-bad=maybe',
        ])
        for gid in ('g-cn', 'g-cn2', 'g-on', 'g-true', 'g-1'):
            self.assertTrue(p._include_bot_messages_for(gid), gid)
        self.assertFalse(p._include_bot_messages_for('g-off'))
        self.assertFalse(p._include_bot_messages_for('g-unlisted'))
        self.assertFalse(p._include_bot_messages_for('g-bad'))

        p._cfg().analysis.include_bot_messages = True
        p._cfg().analysis.include_bot_messages_by_group = '\n'.join([
            'g-cn=关',
            'g-cn2=关闭',
            'g-off=off',
            'g-false=false',
            'g-0=0',
            'g-on=开',
            'g-bad=unknown',
        ])
        for gid in ('g-cn', 'g-cn2', 'g-off', 'g-false', 'g-0'):
            self.assertFalse(p._include_bot_messages_for(gid), gid)
        self.assertTrue(p._include_bot_messages_for('g-on'))
        self.assertTrue(p._include_bot_messages_for('g-unlisted'))
        self.assertTrue(p._include_bot_messages_for('g-bad'))

    async def test_collect_respects_per_group_override_isolation(self):
        p = self.plugin(enabled=False)
        p._cfg().analysis.include_bot_messages_by_group = 'group-1=开'
        own1 = message('bot-1', '群1机器人发言，应该被统计进去。', 'Test bot', group_id='group-1', session_id='s-1')
        own2 = message('bot-1', '群2机器人发言，不应该被统计进去。', 'Test bot', group_id='group-2', session_id='s-2')
        with patch.object(p, '_whitelist_ids', return_value=None):
            await p.collect(message=own1)
            await p.collect(message=own2)
        self.assertIn('s-1', p._stats['chats'])
        self.assertNotIn('s-2', p._stats['chats'])

        # 反向：总开关开 + 单群覆盖关
        p2 = self.plugin(enabled=True)
        p2._cfg().analysis.include_bot_messages_by_group = 'group-2=关'
        with patch.object(p2, '_whitelist_ids', return_value=None):
            await p2.collect(message=own1)
            await p2.collect(message=own2)
        self.assertIn('s-1', p2._stats['chats'])
        self.assertNotIn('s-2', p2._stats['chats'])

    async def test_rebuild_and_multiday_slice_respect_per_group_override(self):
        p = self.plugin(enabled=False)
        p._cfg().analysis.include_bot_messages_by_group = 'group-1=开\ngroup-2=关'
        calls = []

        async def fetch(capability, **kwargs):
            calls.append((kwargs['chat_id'], kwargs['filter_mai']))
            return {'success': True, 'messages': [message('bot-1', '机器人发言。', 'Test bot',
                                                          group_id='group-1', session_id=kwargs['chat_id'])]}

        p.ctx.call_capability.side_effect = fetch
        # 1) 冷启动（_stats 为空），显式传第 3 参 group_id
        await p._rebuild_day_from_db('s-1', DAY, 'group-1')
        self.assertEqual(p._stats['chats']['s-1']['group_id'], 'group-1')
        # 2) 仅传 2 参，经 _stats 反查 group_id
        await p._rebuild_day_from_db('s-1', DAY)
        # 3) _stats 为空且为 group-2（关）
        await p._rebuild_day_from_db('s-2', DAY, 'group-2')
        # 4) 多天分片拉库同样遵循按群覆盖
        await p._fetch_slice_from_db('s-1', NOW - 3600, NOW, 'group-1')
        await p._fetch_slice_from_db('s-2', NOW - 3600, NOW, 'group-2')
        await p._fetch_slice_from_db('s-3', NOW - 3600, NOW, 'group-3')

        self.assertEqual(calls, [
            ('s-1', False),
            ('s-1', False),
            ('s-2', True),
            ('s-1', False),
            ('s-2', True),
            ('s-3', True),
        ])

    async def test_webui_config_save_overview_and_schema_for_bot_messages(self):
        p = self.plugin(enabled=False)
        with tempfile.TemporaryDirectory() as tmp:
            p._ctx.paths = SimpleNamespace(data_dir=Path(tmp))
            p._config_save_lock = asyncio.Lock()
            p._config_toml_path = str(Path(tmp) / 'config.toml')
            p._report_store = module.ReportStore(Path(tmp))
            p._jobs = module.JobManager(lambda c: None, Mock())
            p.on_config_update = AsyncMock()

            r1 = await p.webui_config_save('analysis', 'include_bot_messages', 'on')
            self.assertTrue(r1['saved'], r1)
            self.assertTrue(p._cfg().analysis.include_bot_messages)

            r2 = await p.webui_config_save('analysis', 'include_bot_messages_by_group', 'group-1=开\ngroup-2=关')
            self.assertTrue(r2['saved'], r2)
            self.assertEqual(p._cfg().analysis.include_bot_messages_by_group, 'group-1=开\ngroup-2=关')
            self.assertEqual(p.on_config_update.await_count, 2)
            toml_text = Path(p._config_toml_path).read_text(encoding='utf-8')
            self.assertIn('include_bot_messages = true', toml_text)
            self.assertIn('include_bot_messages_by_group', toml_text)

            ov = await p.webui_overview()
            self.assertTrue(ov['config_view']['include_bot_messages'])
            self.assertEqual(ov['config_view']['include_bot_messages_by_group'], 'group-1=开\ngroup-2=关')

            schema = p.get_webui_config_schema()
            fields = schema['sections']['analysis']['fields']
            self.assertIn('include_bot_messages_by_group', fields)
            self.assertTrue(fields['include_bot_messages_by_group']['label'])
            self.assertTrue(fields['include_bot_messages_by_group']['hint'])
            self.assertEqual(fields['include_bot_messages_by_group']['ui_type'], 'textarea')


if __name__ == '__main__':
    unittest.main()
