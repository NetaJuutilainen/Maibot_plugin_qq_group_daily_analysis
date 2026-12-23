import asyncio
import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from datetime import date, datetime, timedelta

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('daily_analysis_wiring', ROOT / 'plugin.py', submodule_search_locations=[str(ROOT)])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
DAY = date.today().isoformat()


def png_bytes(color='white'):
    stream = io.BytesIO()
    Image.new('RGB', (24, 48), color).save(stream, format='PNG')
    return stream.getvalue()


def png_base64(color='white'):
    return base64.b64encode(png_bytes(color)).decode('ascii')


ANALYSIS = {
    'topics': [{'topic': '今日话题', 'contributors': ['[10001]'], 'detail': '[10001] 主导了讨论'}],
    'titles': [{'user_id': '10001', 'name': '小明', 'title': '水群之王', 'mbti': '', 'reason': ''}],
    'quotes': [{'content': '[10001] 的金句', 'sender': '[10001]', 'reason': '好笑'}],
    'quality': None,
}


def _op(api_name):
    """drawpic_submit / drawpic_submit_v2 → submit（兼容 2.3.0 无后缀与旧版 _v2）。"""
    operation = api_name[len('maimai-drawpic-plugin.drawpic_'):]
    return operation[:-len('_v2')] if operation.endswith('_v2') else operation


class FakeDrawpic:
    """脚本化的 drawpic v2 对端：业务字典直达（宿主+SDK 已双层解包）+ 可注入的受理/进度/传输故障。"""

    def __init__(self, blob=None):
        self.calls = []
        self.blob = blob if blob is not None else png_bytes()
        self.available = True
        self.submit_raises = False
        self.submit_result = {'accepted': True, 'task_id': 'task-1', 'reused': False}
        self.task_results = [{'task_id': 'task-1', 'status': 'completed', 'error': None, 'retry_after_ms': 0}]
        self.task_raises = False
        self.task_gate = None
        self.request_result = {'task_id': 'task-1', 'status': 'completed', 'error': None}

    async def get(self, name, *, version=''):
        return {'api': name, 'version': version} if self.available else None

    async def call(self, name, *, version='', **kwargs):
        self.calls.append((name, kwargs))
        operation = _op(name)
        if operation == 'submit':
            if self.submit_raises:
                raise RuntimeError('transport down')
            result = dict(self.submit_result)
            result['request_id'] = kwargs['request_id']
            return result
        if operation == 'task':
            if self.task_gate is not None:
                await self.task_gate.wait()
            if self.task_raises:
                raise RuntimeError('transport down')
            index = min(len([c for c in self.calls if c[0] == name]) - 1, len(self.task_results) - 1)
            return dict(self.task_results[index])
        if operation == 'request':
            return dict(self.request_result)
        if operation == 'cancel':
            return {'task_id': kwargs['task_id'], 'status': 'cancelled',
                    'cancel_requested': True, 'upstream_cancelled': None}
        if operation == 'image':
            offset = kwargs['offset']
            block = self.blob[offset:offset + 192 * 1024]
            next_offset = offset + len(block)
            return {
                'data': base64.b64encode(block).decode('ascii'), 'offset': offset,
                'next_offset': next_offset, 'size': len(self.blob),
                'done': next_offset == len(self.blob), 'mime': 'image/png', 'error': None}
        raise AssertionError(f'unexpected operation {operation}')

    def ops(self):
        return [_op(name) for name, _ in self.calls]

    def kwargs_for(self, operation):
        return [kwargs for name, kwargs in self.calls if _op(name) == operation]


class ComicWiringTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.p = module.GroupDailyAnalysisPlugin()
        self.p._plugin_config_instance = module.DailyAnalysisConfig()
        self.api = FakeDrawpic()
        self.p._ctx = SimpleNamespace(
            logger=Mock(), paths=SimpleNamespace(data_dir=Path(self.temp.name)),
            send=SimpleNamespace(image=AsyncMock(return_value=True), text=AsyncMock()),
            api=self.api, webui=SimpleNamespace(claim_upload=AsyncMock()),
            call_capability=AsyncMock(return_value={'image_base64': png_base64()}))
        self.p._report_store = module.ReportStore(Path(self.temp.name))
        self.p._comic_book = module.ComicRequestBook(Path(self.temp.name) / 'comic_requests.json')
        self.p._drawpic_probe = None
        self.p._config_save_lock = asyncio.Lock()
        self.p._config_toml_path = ''
        self.p._live_persona_cache = None
        self.p._live_persona_ts = 0.0
        self.p._tasks = []
        self.p._jobs = module.JobManager(self.p._spawn, Mock())
        self.p._stats = {'chats': {'stream': {'group_id': '123', 'name': '测试群', 'last_daily': '',
                                            'days': {DAY: {'total': 20, 'users': {}, 'sample': [], 'hours': [0] * 24}}}}}
        self.p._call_llm_json = AsyncMock(return_value=None)
        self.p._comic_cfg().enabled = True

    async def asyncTearDown(self):
        tasks = list(self.p._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def save_daily(self, analysis=None, context=None):
        return self.p._report_store.save('123', DAY, png_base64(), '<html>report</html>',
                                         {'group_name': '测试群', 'theme': 'atri', 'message_count': 20,
                                          'analysis': ANALYSIS if analysis is None else analysis}, context)

    def save_comic(self, **meta):
        return self.p._report_store.save_comic('123', DAY, png_base64(), {
            'group_name': '测试群', 'style': 'four_panel', 'request_id': 'comic-abcdef123456',
            'task_id': 'task-1', 'prompt': 'p', 'storyboard': {}, 'message_count': 20,
            'version': '1.5.0', **meta})

    async def wait_for_operation(self):
        await asyncio.gather(*list(self.p._jobs._tasks.values()), return_exceptions=True)

    async def drain(self):
        for _ in range(100):
            tasks = list(self.p._tasks)
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)
        raise AssertionError('background tasks did not drain')

    def operation(self):
        return next(job for job in self.p._jobs.snapshot() if job['kind'] == 'comic')

    def book_entry(self):
        return self.p._comic_book.latest('123', DAY)

    async def test_draw_validation_chain(self):
        self.p._comic_cfg().enabled = False
        self.assertFalse((await self.p.webui_draw('123'))['accepted'])
        self.p._comic_cfg().enabled = True
        for group, day, style in [('../123', '', ''), ('123', '2999-01-01', ''), ('123', 'bad', ''),
                                  ('123', '', 'unknown')]:
            with self.subTest(group=group, day=day, style=style):
                self.assertFalse((await self.p.webui_draw(group, day, style))['accepted'])
        self.assertFalse((await self.p.webui_draw('123'))['accepted'])  # 无日报存档
        self.save_daily()
        self.api.available = False
        self.p._drawpic_probe = None
        self.assertFalse((await self.p.webui_draw('123'))['accepted'])
        self.api.available = True
        self.p._drawpic_probe = None
        self.api.task_gate = asyncio.Event()
        self.api.task_results = [{'task_id': 'task-1', 'status': 'running', 'error': None}]
        self.assertTrue((await self.p.webui_draw('123'))['accepted'])
        self.assertFalse((await self.p.webui_draw('123'))['accepted'])  # 同群互斥
        self.assertTrue((await self.p.webui_cancel('123'))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'cancelled')

    async def test_draw_pipeline_happy_path(self):
        self.save_daily(context={'user_names': {'10001': '小明'}})
        self.assertTrue((await self.p.webui_draw('123', DAY, 'four_panel'))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'succeeded')
        self.assertEqual(self.api.ops()[0], 'submit')
        self.assertNotIn('request', self.api.ops())
        submit = self.api.kwargs_for('submit')[0]
        self.assertEqual(submit['stream_id'], '')
        entry = self.book_entry()
        self.assertEqual(submit['request_id'], entry['request_id'])
        self.assertEqual((entry['status'], entry['sent'], entry['task_id']), ('completed', True, 'task-1'))
        self.assertIn('小明', submit['prompt'])
        self.assertNotIn('[10001]', submit['prompt'])
        detail = self.p._report_store.comic_detail('123', DAY)
        self.assertTrue(detail['sent'])
        self.assertEqual(detail['request_id'], entry['request_id'])
        self.p.ctx.send.image.assert_awaited_once_with(base64.b64encode(self.api.blob).decode('ascii'), 'stream')
        self.p.ctx.send.text.assert_awaited_once()
        self.p._call_llm_json.assert_awaited_once()

    async def test_archive_disabled_skips_comic_save_but_still_sends(self):
        self.save_daily()
        self.p._cfg().report.local_archive_enabled = False
        self.assertTrue((await self.p.webui_draw('123', DAY, 'four_panel'))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'succeeded')
        self.assertEqual(self.p._report_store.list_comics()['total'], 0)
        entry = self.book_entry()
        self.assertEqual((entry['status'], entry['sent']), ('completed', True))
        self.p.ctx.send.image.assert_awaited_once()

    async def test_draw_submit_unknown_keeps_request_key(self):
        self.save_daily()
        self.api.submit_raises = True
        await self.p.webui_draw('123')
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'failed')
        entry = self.book_entry()
        self.assertEqual(entry['status'], 'unknown')
        self.assertIn(entry['request_id'], [row['request_id'] for row in self.p._comic_book.recoverable()])
        self.assertEqual(len(self.api.kwargs_for('submit')), 1)
        self.assertIn('恢复', self.operation()['error'])

    async def test_draw_not_accepted_records_business_code(self):
        self.save_daily()
        self.api.submit_result = {'accepted': False, 'task_id': None,
                                  'error': {'code': 'CONCURRENCY_LIMIT', 'message': '任务已满',
                                            'retry_query': False, 'retry_submit': True}}
        await self.p.webui_draw('123')
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'failed')
        self.assertEqual(self.book_entry()['status'], 'not_accepted')
        self.assertIn('CONCURRENCY_LIMIT', self.book_entry()['error'])
        self.assertEqual(self.p._comic_book.recoverable(), [])

    async def test_wait_timeout_keeps_progress_for_resume(self):
        self.save_daily()
        self.api.task_results = [{'task_id': 'task-1', 'status': 'running', 'error': None, 'retry_after_ms': 0}]
        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 301]))
        with patch.object(module, 'time', clock):
            await self.p.webui_draw('123')
            await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'failed')
        self.assertIn('超时', self.operation()['error'])
        self.assertEqual(self.book_entry()['status'], 'running')
        self.assertEqual(len(self.p._comic_book.recoverable()), 1)

    async def test_wait_rpc_failure_retries_then_keeps_key(self):
        self.save_daily()
        self.api.task_raises = True
        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 0, 301]))
        with patch.object(module, 'time', clock), patch.object(module.asyncio, 'sleep', new=AsyncMock()):
            await self.p.webui_draw('123')
            await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'failed')
        self.assertEqual(self.book_entry()['status'], 'unknown')
        self.assertEqual(len(self.api.kwargs_for('task')), 2)

    async def test_cancel_notifies_remote_and_marks_book(self):
        self.save_daily()
        self.api.task_gate = asyncio.Event()
        self.api.task_results = [{'task_id': 'task-1', 'status': 'running', 'error': None}]
        await self.p.webui_draw('123')
        for _ in range(300):
            if self.api.kwargs_for('task'):
                break
            await asyncio.sleep(0.01)
        self.assertTrue(self.api.kwargs_for('task'))
        self.assertTrue((await self.p.webui_cancel('123'))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'cancelled')
        self.assertEqual(self.book_entry()['status'], 'cancelled')
        self.assertEqual(len(self.api.kwargs_for('cancel')), 1)
        self.assertEqual(self.p._report_store.list_comics()['total'], 0)

    async def test_resume_archived_unsent_only_resends(self):
        self.save_daily()
        self.save_comic()
        self.p._comic_book.record('comic-abcdef123456', '123', DAY, 'four_panel', 'p')
        self.p._comic_book.update('comic-abcdef123456', task_id='task-1', status='completed')
        self.assertTrue((await self.p.webui_comic_resume('123', DAY))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'succeeded')
        self.assertEqual(self.api.calls, [])
        self.p.ctx.send.image.assert_awaited_once()
        self.assertTrue(self.p._report_store.comic_detail('123', DAY)['sent'])
        self.assertTrue(self.book_entry()['sent'])

    async def test_resume_recovers_by_request_key_without_submit(self):
        self.save_daily()
        self.p._comic_book.record('comic-abcdef123456', '123', DAY, 'four_panel', 'p')
        self.assertTrue((await self.p.webui_comic_resume('123', DAY))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'succeeded')
        self.assertEqual(self.api.ops()[0], 'request')
        self.assertNotIn('submit', self.api.ops())
        entry = self.book_entry()
        self.assertEqual((entry['task_id'], entry['status'], entry['sent']), ('task-1', 'completed', True))
        self.assertTrue(self.p._report_store.comic_detail('123', DAY)['sent'])

    async def test_resume_request_not_found_fails_without_resubmit(self):
        self.save_daily()
        self.p._comic_book.record('comic-abcdef123456', '123', DAY, 'four_panel', 'p')
        self.api.request_result = {'error': {'code': 'REQUEST_NOT_FOUND', 'message': ''}}
        await self.p.webui_comic_resume('123', DAY)
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'failed')
        self.assertEqual(self.book_entry()['status'], 'failed')
        self.assertNotIn('submit', self.api.ops())

    async def test_resume_rejects_when_nothing_recoverable(self):
        self.assertFalse((await self.p.webui_comic_resume('123', DAY))['accepted'])
        self.p._comic_book.record('comic-abcdef123456', '123', DAY, 'four_panel', 'p')
        self.p._comic_book.update('comic-abcdef123456', status='completed', sent=True)
        self.assertFalse((await self.p.webui_comic_resume('123', DAY))['accepted'])
        self.p._comic_book.update('comic-abcdef123456', status='failed')
        self.assertFalse((await self.p.webui_comic_resume('123', DAY))['accepted'])
        self.assertFalse((await self.p.webui_comic_resume('123', 'bad-day'))['accepted'])

    async def test_comic_forget_guards_and_delete(self):
        self.assertFalse((await self.p.webui_comic_forget('comic-missing00000'))['deleted'])
        self.p._comic_book.record('comic-abcdef123456', '123', DAY, 'four_panel', 'p')
        self.p._comic_book.update('comic-abcdef123456', status='failed')
        self.assertFalse((await self.p.webui_comic_forget('comic-abcdef123456'))['deleted'])
        self.p._comic_book.update('comic-abcdef123456', status='unknown')
        with patch.object(self.p._jobs, 'active_for', return_value={'job_id': 'busy'}):
            self.assertFalse((await self.p.webui_comic_forget('comic-abcdef123456'))['deleted'])
        self.assertTrue((await self.p.webui_comic_forget('comic-abcdef123456'))['deleted'])
        self.assertIsNone(self.p._comic_book.get('comic-abcdef123456'))
        self.p._comic_book.record('comic-fedcba654321', '123', DAY, 'four_panel', 'p')
        self.p._comic_book.update('comic-fedcba654321', status='completed', sent=True)
        self.assertFalse((await self.p.webui_comic_forget('comic-fedcba654321'))['deleted'])

    async def test_tool_get_report_markdown_desensitizes_and_slides(self):
        self.save_daily()
        md = await self.p.tool_get_report(group='123', date='今天', group_id='123')
        self.assertIn('日报', md)
        self.assertIn('小明', md)
        self.assertNotIn('[10001]', md)
        # 未来日期回滑到最近一份存档
        md2 = await self.p.tool_get_report(group='测试群', date='2099-01-01', group_id='123')
        self.assertIn('日报', md2)
        self.p._report_cfg().command_admins = '999'
        self.assertIn('未找到匹配的群', await self.p.tool_get_report(group='不存在的群', user_id='999', group_id='123'))

    async def test_tool_get_report_cross_group_and_dm_permission_boundary(self):
        self.save_daily()
        self.p._stats['chats']['secret-stream'] = {
            'group_id': '456', 'name': '隐私群', 'last_daily': '',
            'days': {DAY: {'total': 30, 'users': {}, 'sample': [], 'hours': [0] * 24}},
        }
        secret_analysis = {
            'topics': [{'topic': '绝密话题', 'contributors': ['20002'], 'detail': '仅供本群查看'}],
            'titles': [{'user_id': '20002', 'name': '小红', 'title': '保密官'}],
            'quotes': [{'sender': '小红', 'content': '秘密金句'}],
        }
        self.p._report_store.save('456', DAY, png_base64(), '<html>secret</html>',
                                  {'group_name': '隐私群', 'theme': 'atri', 'message_count': 30,
                                   'analysis': secret_analysis})

        # 1) command_admins 留空（默认）时：普通群成员仅可查本群，跨群/私聊一律拒绝
        self.p._report_cfg().command_admins = ''
        for grp in ('', '123', '测试群'):
            md = await self.p.tool_get_report(group=grp, date='今天', group_id='123', user_id='1')
            self.assertIn('测试群', md)
            self.assertNotIn('绝密话题', md)
        for blocked_grp in ('456', '隐私群'):
            denied = await self.p.tool_get_report(group=blocked_grp, date='今天', group_id='123', user_id='1')
            self.assertIn('仅可查询当前群聊', denied)
            self.assertNotIn('绝密话题', denied)
            self.assertNotIn('保密官', denied)
        dm_denied = await self.p.tool_get_report(group='123', date='今天', user_id='1')
        self.assertIn('私聊', dm_denied)
        self.assertNotIn('测试群 日报', dm_denied)

        # 2) 显式配置 command_admins 后：管理员（含 qq: 前缀）可跨群/私聊查询，普通成员仍被拒
        self.p._report_cfg().command_admins = '999'
        for admin_uid in ('999', 'qq:999'):
            cross_by_id = await self.p.tool_get_report(group='456', date='今天', group_id='123', user_id=admin_uid)
            self.assertIn('绝密话题', cross_by_id)
            cross_by_name = await self.p.tool_get_report(group='隐私群', date='今天', group_id='123', user_id=admin_uid)
            self.assertIn('秘密金句', cross_by_name)
        dm_admin = await self.p.tool_get_report(group='隐私群', date='今天', user_id='999')
        self.assertIn('绝密话题', dm_admin)
        dm_admin_empty = await self.p.tool_get_report(group='', date='今天', user_id='999')
        self.assertIn('请提供要查询的群号或群名关键词', dm_admin_empty)
        self.assertIn('仅可查询当前群聊',
                      await self.p.tool_get_report(group='456', date='今天', group_id='123', user_id='1'))
        self.assertIn('私聊', await self.p.tool_get_report(group='123', date='今天', user_id='1'))

        # 3) 本群不在白名单时同样禁止查询
        self.p._report_cfg().chat_whitelist = '456'
        self.assertIn('不在白名单', await self.p.tool_get_report(group='', date='今天', group_id='123', user_id='1'))
        self.p._report_cfg().chat_whitelist = ''

        # 4) tool_trigger 拒绝私聊无 group_id，并兼容顶层 group_id 传参
        self.assertIn('群聊', await self.p.tool_trigger(stream_id='dm-stream', user_id='999'))
        with patch.object(self.p, '_rebuild_day_from_db', AsyncMock()), \
                patch.object(self.p, '_day_total', return_value=100):
            accepted = await self.p.tool_trigger(stream_id='stream', group_id='123', user_id='999')
        self.assertIn('已受理', accepted)
        await self.wait_for_operation()

    async def test_tool_trigger_admin_gate_and_accept(self):
        self.p._report_cfg().command_admins = '999'
        kwargs = {'stream_id': 'stream', 'message': {'message_info': {'group_info': {'group_id': '123'}}}}
        self.assertIn('仅管理员', await self.p.tool_trigger(user_id='1', **kwargs))
        with patch.object(self.p, '_rebuild_day_from_db', AsyncMock()), \
                patch.object(self.p, '_day_total', return_value=100):
            res = await self.p.tool_trigger(user_id='999', **kwargs)
        self.assertIn('已受理', res)
        await self.wait_for_operation()

    async def test_style_rotation_sequential_shuffle_and_reset(self):
        ccfg = self.p._comic_cfg()
        ccfg.style_rotation = 'sequential'
        ccfg.rotation_styles = 'four_panel\nposter'
        self.assertEqual(self.p._pick_comic_style('123'), 'four_panel')
        self.assertEqual(self.p._pick_comic_style('123'), 'poster')
        self.assertEqual(self.p._pick_comic_style('123'), 'four_panel')
        self.assertTrue((await self.p.webui_comic_rotation_reset('all'))['reset'])
        self.assertEqual(self.p._pick_comic_style('123'), 'four_panel')
        ccfg.style_rotation = 'shuffle'
        seen = [self.p._pick_comic_style('123') for _ in range(2)]
        self.assertEqual(sorted(seen), ['four_panel', 'poster'])
        ccfg.style_rotation = 'off'
        ccfg.style = 'poster'
        self.assertEqual(self.p._pick_comic_style('123'), 'poster')

    async def test_character_schemes_and_daily_random(self):
        cfg_path = Path(tempfile.mkdtemp()) / 'config.toml'
        self.p._config_toml_path = str(cfg_path)
        r1 = await self.p.webui_comic_character_save(name='麦麦', persona='粉发', scene_prompt='教室')
        self.assertTrue(r1['saved'])
        cid = r1['id']
        self.assertTrue((await self.p.webui_comic_character_save(name='原创', persona='蓝发'))['saved'])
        self.assertEqual(len(self.p._comic_characters()), 2)
        self.assertTrue((await self.p.webui_comic_character_set_active(cid))['saved'])
        self.assertEqual(self.p._active_character('123')['id'], cid)
        # 当前角色必须落盘：否则插件热重载/更新后从 config.toml 重建会把它清空
        self.assertIn(f'active_character = "{cid}"', cfg_path.read_text(encoding='utf-8'))
        self.p._comic_cfg().daily_random_character = True
        self.assertEqual(self.p._active_character('123')['id'], self.p._active_character('456')['id'])
        self.p._comic_cfg().daily_random_character = False
        self.assertTrue((await self.p.webui_comic_character_delete(cid))['deleted'])
        self.assertEqual(len(self.p._comic_characters()), 1)
        self.assertIn('active_character = ""', cfg_path.read_text(encoding='utf-8'))
        self.assertFalse((await self.p.webui_comic_character_delete('nope'))['deleted'])

    async def test_storyboard_includes_character_extra(self):
        await self.p._comic_storyboard(ANALYSIS, '群', DAY, 'four_panel', extra='粉发角色')
        self.assertIn('粉发角色', self.p._call_llm_json.call_args[0][0])

    async def test_stats_storage_and_bulk_delete(self):
        self.save_daily()
        s = await self.p.webui_stats(7)
        self.assertEqual(s['range_days'], 7)
        self.assertGreaterEqual(s['total_reports'], 1)
        self.assertGreaterEqual(s['total_messages'], 1)
        st = await self.p.webui_storage()
        self.assertTrue(any(p['key'] == 'reports' for p in st['partitions']))
        self.assertGreaterEqual(len(st['reports']), 1)
        keys = ','.join(f"{r['group_id']}|{r['day']}" for r in st['reports'])
        self.assertGreaterEqual((await self.p.webui_storage_delete(keys))['deleted'], 1)
        self.assertIn('cleared', await self.p.webui_cache_clear())

    async def test_comic_prefs_override_rotation_and_daily(self):
        self.assertTrue((await self.p.webui_comic_prefs_set(style_rotation='sequential', daily_random_character=True))['saved'])
        self.assertEqual(self.p._eff_rotation()[0], 'sequential')
        self.assertTrue(self.p._eff_daily_random())
        self.assertEqual(self.p._pick_comic_style('123'), 'four_panel')
        self.assertTrue((await self.p.webui_comic_prefs_set(style_rotation='off', daily_random_character=False))['saved'])
        self.assertFalse(self.p._eff_daily_random())

    async def test_style_by_group_policy(self):
        # 默认无按群固定：跟随全局（off → 默认风格），不写轮换进度
        self.assertEqual(self.p._pick_comic_style('123'), 'four_panel')
        self.assertEqual(self.p._fixed_style_for('123'), '')
        self.assertEqual(self.p._load_rotation(), {})
        # 固定风格生效且优先于轮换，且不消耗进度
        self.assertTrue((await self.p.webui_comic_style_by_group_set('123', 'noir'))['saved'])
        await self.p.webui_comic_prefs_set(style_rotation='sequential')
        self.assertEqual(self.p._fixed_style_for('123'), 'noir')
        self.assertEqual(self.p._pick_comic_style('123'), 'noir')
        self.assertEqual(self.p._load_rotation(), {})
        # 未固定的群照常轮换并记录进度（全局顺序：首个为 four_panel）
        self.assertEqual(self.p._pick_comic_style('456'), 'four_panel')
        self.assertEqual(self.p._load_rotation().get('global', {}).get('index'), 1)
        # 非法风格拒绝；清空 = 恢复跟随全局；overview 暴露映射
        self.assertFalse((await self.p.webui_comic_style_by_group_set('123', 'bogus'))['saved'])
        self.assertTrue((await self.p.webui_comic_style_by_group_set('123', ''))['saved'])
        self.assertEqual(self.p._fixed_style_for('123'), '')
        self.assertEqual((await self.p.webui_comic_overview())['style_by_group'], {})

    async def test_storyboard_panels_and_config_save(self):
        import tomllib
        tmp = Path(tempfile.mkdtemp())
        cfg_path = tmp / 'config.toml'
        cfg_path.write_text('[comic]\nstoryboard_panels = 5 # keepme\n', encoding='utf-8')
        self.p._config_toml_path = str(cfg_path)
        # 用户默认 5 格：resolver → 分镜 prompt 与绘图 prompt 都按 5，且清掉单幅措辞
        self.assertEqual(self.p._eff_storyboard_panels('ukiyoe'), 5)
        prompt = module.storyboard_prompt({'topics': [], 'quotes': []}, 'G', '2026-11-16', 'ukiyoe', 5)
        self.assertIn('恰好 5 个画面', prompt)
        self.assertIn('五格', prompt)
        draw = module.build_draw_prompt({'title': 't', 'panels': [{'scene': f's{i}'} for i in range(5)]},
                                        'ukiyoe', 'G', '2026-11-16', panel_count=5)
        self.assertIn('恰好分为5格', draw)
        self.assertNotIn('单幅', draw)
        sb = module.normalize_storyboard({'title': 'x', 'panels': [{'scene': f'p{i}'} for i in range(9)]},
                                         'ukiyoe', {'topics': [], 'quotes': []}, 'G', 5)
        self.assertEqual(len(sb['panels']), 5)
        # config_save：落盘（tomlkit 保留注释）+ 热生效
        self.assertTrue((await self.p.webui_config_save('comic', 'storyboard_panels', '9'))['saved'])
        self.assertEqual(self.p._eff_storyboard_panels('ukiyoe'), 9)
        self.assertIn('# keepme', cfg_path.read_text(encoding='utf-8'))
        tomllib.loads(cfg_path.read_text(encoding='utf-8'))
        # 非法值 / 越界 / 白名单外 / 非法枚举 一律拒绝
        self.assertFalse((await self.p.webui_config_save('comic', 'storyboard_panels', '12'))['saved'])
        self.assertFalse((await self.p.webui_config_save('comic', 'llm_model_task', 'utils'))['saved'])
        self.assertFalse((await self.p.webui_config_save('report', 'daily_theme', 'nope'))['saved'])
        # 枚举与布尔强转 + 热生效
        self.assertTrue((await self.p.webui_config_save('report', 'daily_theme', 'hack'))['saved'])
        self.assertEqual(self.p.config.report.daily_theme, 'hack')
        self.assertTrue((await self.p.webui_config_save('comic', 'album_upload_enabled', 'on'))['saved'])
        self.assertTrue(self.p._comic_cfg().album_upload_enabled)
        # 0 = 跟随风格预设
        self.assertTrue((await self.p.webui_config_save('comic', 'storyboard_panels', '0'))['saved'])
        self.assertEqual(self.p._eff_storyboard_panels('ukiyoe'), 4)
        self.assertEqual(self.p._eff_storyboard_panels('four_panel'), 4)
        # 漫画相册条目式：全局 album_name 退出 WebUI 白名单，按群映射生效
        self.assertFalse((await self.p.webui_config_save('comic', 'album_name', 'x'))['saved'])
        self.assertTrue((await self.p.webui_config_save('comic', 'album_name_by_group', '123=漫画'))['saved'])
        self.assertEqual(self.p._comic_album_name_for('123'), '漫画')
        self.assertEqual(self.p._comic_album_name_for('456'), '')
        # 报告参数：theme_by_group 回写并在 overview 暴露
        self.assertTrue((await self.p.webui_config_save('report', 'theme_by_group', '123=hack'))['saved'])
        overview = await self.p.webui_overview()
        self.assertEqual(overview['config_view']['theme_by_group'], '123=hack')
        self.assertEqual(overview['config_view']['daily_theme'], 'hack')
        # 群开关名单三键可回写（日报开关/白名单/漫画联动）
        for section, key in (('report', 'daily_report_groups'), ('report', 'chat_whitelist'), ('comic', 'groups')):
            self.assertTrue((await self.p.webui_config_save(section, key, '123'))['saved'])
        # prompts 节两键可回写 + 分析人设三态
        self.assertTrue((await self.p.webui_config_save('prompts', 'analysis_persona', '咸鱼AI'))['saved'])
        self.assertTrue((await self.p.webui_config_save('prompts', 'analysis_persona_mode', 'live'))['saved'])
        self.assertEqual(self.p.config.prompts.analysis_persona_mode, 'live')
        with patch.object(self.p._ctx, 'call_capability',
                          AsyncMock(return_value={'success': True, 'result': {'personality': '你是麦麦，一只鲸鱼女仆娘', 'behavior_style': ''}})):
            self.assertEqual(await self.p._resolve_analysis_persona(), '你是麦麦，一只鲸鱼女仆娘')
        with patch.object(self.p._ctx, 'call_capability', AsyncMock(side_effect=RuntimeError('boom'))):
            self.assertEqual(await self.p._live_persona_text(max_age=0.0), '你是麦麦，一只鲸鱼女仆娘')  # 失败回落缓存
        self.assertTrue((await self.p.webui_config_save('prompts', 'analysis_persona_mode', 'none'))['saved'])
        self.assertEqual(await self.p._resolve_analysis_persona(), '')
        self.assertTrue((await self.p.webui_config_save('prompts', 'analysis_persona_mode', 'text'))['saved'])
        self.assertEqual(await self.p._resolve_analysis_persona(), '咸鱼AI')
        # 人设模板：保存/列举/删除
        r = await self.p.webui_persona_template_save(name='麦麦', text='你是麦麦')
        self.assertTrue(r['saved'])
        tid = r['id']
        self.assertTrue(any(t['id'] == tid for t in self.p._persona_templates()))
        self.assertTrue((await self.p.webui_persona_template_delete(id=tid))['deleted'])
        self.assertFalse(any(t['id'] == tid for t in self.p._persona_templates()))
        # 漫画角色方案 live 字段：保存即存，管线注入实时人设
        c = await self.p.webui_comic_character_save(name='实时方案', persona='备用人设', live=True)
        self.assertTrue(c['saved'])
        self.assertTrue(next(r for r in self.p._comic_characters() if r['id'] == c['id'])['live'])

    async def test_token_stats_and_events(self):
        billed = [
            {'timestamp': date.today().isoformat() + 'T10:00:00', 'model_assign_name': 'm', 'model_name': 'mi', 'cost': 0.02},
            {'timestamp': date.today().isoformat() + 'T11:00:00', 'model_assign_name': 'm', 'model_name': 'mi', 'cost': 0.03},
            {'timestamp': (date.today() - timedelta(days=1)).isoformat() + 'T09:00:00', 'model_assign_name': 'free', 'model_name': 'fi', 'cost': 0.0},
            {'timestamp': (date.today() - timedelta(days=9)).isoformat() + 'T09:00:00', 'model_assign_name': 'old', 'model_name': 'oi', 'cost': 9.99},
        ]
        cap_spy = AsyncMock(side_effect=lambda name, **kw: billed if name == 'database.query' else {})
        with patch.object(self.p._ctx, 'call_capability', cap_spy):
            r0 = await self.p.webui_token_stats(7)
        self.assertTrue(r0['available'])
        self.assertEqual(len(r0['trend']['timestamps']), 7)
        self.assertEqual(r0['trend']['sum_total'], 0)
        self.assertEqual(r0['model_pie'], [])
        self.assertEqual(r0['module_pie'], [])
        self.assertNotIn('provider_pie', r0)
        self.assertFalse(any(str(c.args[0]).startswith('statistics.') for c in cap_spy.call_args_list))
        self.assertTrue(r0['cost_available'])
        self.assertAlmostEqual(r0['cost_total'], 0.05)
        self.assertEqual(r0['cost_pie'], [{'name': 'm', 'value': 0.05}])
        self.p._record_llm_usage({'success': True, 'model_name': 'm', 'prompt_tokens': 10,
                                  'completion_tokens': 5, 'total_tokens': 15}, 'utils', 1.5)
        self.p._record_llm_usage({'success': False, 'model_name': 'm', 'prompt_tokens': 1,
                                  'completion_tokens': 0, 'total_tokens': 1}, 'utils', 0.5)
        with patch.object(self.p._ctx, 'call_capability', cap_spy):
            r2 = await self.p.webui_token_stats(7)
        self.assertTrue(r2['available'])
        self.assertEqual(r2['trend']['sum_total'], 16)
        self.assertEqual(r2['trend']['total'][-1], 16)
        self.assertEqual(r2['trend']['prompt'][-1], 11)
        self.assertEqual(r2['trend']['requests'][-1], 2)
        self.assertEqual(r2['model_pie'], [{'name': 'm', 'value': 16}])
        self.assertEqual(r2['module_pie'], [{'name': 'utils', 'value': 16}])
        self.assertEqual(r2['tasks'][0]['task'], 'utils')
        self.assertEqual(r2['tasks'][0]['calls'], 2)
        self.assertEqual(r2['tasks'][0]['success'], 1)
        self.assertEqual(r2['cards']['calls_today'], 2)
        self.assertEqual(r2['cards']['success_rate'], 50.0)
        # 宿主计费查询失败/变形 → 花费优雅降级
        with patch.object(self.p._ctx, 'call_capability', AsyncMock(return_value={'success': False, 'error': 'x'})):
            r3 = await self.p.webui_token_stats(7)
        self.assertFalse(r3['cost_available'])
        self.assertIsNone(r3['cost_total'])
        self.assertEqual(r3['cost_pie'], [])
        usage = Path(self.p._ctx.paths.data_dir) / 'llm_usage.json'
        rows = json.loads(usage.read_text(encoding='utf-8'))
        rows.append({'ts': (datetime.now() - timedelta(days=40)).isoformat(timespec='seconds'),
                     'source': 'plugin', 'task': 'utils', 'model': 'm', 'prompt_tokens': 999,
                     'completion_tokens': 0, 'total_tokens': 999, 'success': True, 'ms': 1})
        usage.write_text(json.dumps(rows), encoding='utf-8')
        r5 = await self.p.webui_token_stats(7)
        self.assertEqual(r5['trend']['sum_total'], 16)
        self.assertIn('events', await self.p.webui_events(10))

    async def test_comic_resend_and_delete_guards(self):
        self.save_daily()
        meta = self.save_comic()
        self.assertFalse((await self.p.webui_comic_resend('123', DAY, '0' * 32))['accepted'])
        self.assertTrue((await self.p.webui_comic_resend('123', DAY, meta['revision']))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'succeeded')
        self.assertTrue(self.p._report_store.comic_detail('123', DAY)['sent'])
        with self.assertRaises(ValueError):
            await self.p.webui_delete_comic('123', DAY)
        with self.assertRaises(ValueError):
            await self.p.webui_delete_comic('123', DAY, '0' * 32)
        self.api.task_gate = asyncio.Event()
        self.api.task_results = [{'task_id': 'task-1', 'status': 'running', 'error': None}]
        await self.p.webui_draw('123')
        with self.assertRaises(ValueError):
            await self.p.webui_delete_comic('123', DAY, meta['revision'])
        await self.p.webui_cancel('123')
        await self.wait_for_operation()
        self.assertTrue((await self.p.webui_delete_comic('123', DAY, meta['revision']))['deleted'])
        self.assertEqual(self.p._report_store.list_comics()['total'], 0)
        self.assertTrue(self.p._report_store.detail('123', DAY)['has_image'])

    async def test_upload_ref_lifecycle_and_cap(self):
        self.p._comic_cfg().enabled = False
        with self.assertRaises(ValueError):
            await self.p.webui_upload_ref('upload-0')
        self.p._comic_cfg().enabled = True
        colors = ['white', 'red', 'green', 'blue', 'black']
        ref_ids = []
        for index, color in enumerate(colors):
            path = Path(self.temp.name) / f'upload-{index}.png'
            path.write_bytes(png_bytes(color))
            self.p.ctx.webui.claim_upload.return_value = {'path': str(path)}
            if index < 4:
                result = await self.p.webui_upload_ref(f'upload-{index}')
                ref_ids.append(result['ref_id'])
                self.assertFalse(path.exists())
            else:
                with self.assertRaises(ValueError):
                    await self.p.webui_upload_ref(f'upload-{index}')
        self.assertEqual(len(self.p._comic_refs()), 4)
        thumb = await self.p.webui_comic_ref_thumb(ref_ids[0])
        self.assertTrue(thumb['data_uri'].startswith('data:image/jpeg;base64,'))
        self.assertTrue((await self.p.webui_delete_ref(ref_ids[0]))['deleted'])
        self.assertFalse((await self.p.webui_delete_ref(ref_ids[0]))['deleted'])
        self.assertEqual(len(self.p._comic_refs()), 3)
        with self.assertRaises(ValueError):
            await self.p.webui_delete_ref('../stats.json')
        with self.assertRaises(ValueError):
            await self.p.webui_comic_ref_thumb('../stats.json')

    async def test_ref_preview_lifecycle_and_size_budget(self):
        with self.assertRaises(ValueError):
            await self.p.webui_comic_ref_preview('../stats.json')
        with self.assertRaises(ValueError):
            await self.p.webui_comic_ref_preview('0' * 16 + '.png')
        path = Path(self.temp.name) / 'upload-0.png'
        path.write_bytes(png_bytes('white'))
        self.p.ctx.webui.claim_upload.return_value = {'path': str(path)}
        ref_id = (await self.p.webui_upload_ref('upload-0'))['ref_id']
        preview = await self.p.webui_comic_ref_preview(ref_id)
        self.assertTrue(preview['data_uri'].startswith('data:image/jpeg;base64,'))
        self.assertEqual((preview['width'], preview['height']), (24, 48))

        big = io.BytesIO()
        Image.effect_noise((1200, 1200), 128).convert('RGB').save(big, format='PNG')
        path = Path(self.temp.name) / 'upload-1.png'
        path.write_bytes(big.getvalue())
        self.p.ctx.webui.claim_upload.return_value = {'path': str(path)}
        big_id = (await self.p.webui_upload_ref('upload-1'))['ref_id']
        preview = await self.p.webui_comic_ref_preview(big_id)
        self.assertEqual(preview['width'], preview['height'])
        self.assertLessEqual(preview['width'], 1024)
        self.assertLessEqual(len(base64.b64decode(preview['data_uri'].split(',', 1)[1])), 300 * 1024)

        oversize = self.p._comic_refs_dir() / ('f' * 16 + '.png')
        oversize.write_bytes(b'\0' * (8 * 1024 * 1024 + 1))
        with self.assertRaises(ValueError):
            await self.p.webui_comic_ref_preview(oversize.name)

    async def test_rename_ref_lifecycle(self):
        path = Path(self.temp.name) / 'upload-0.png'
        path.write_bytes(png_bytes('white'))
        self.p.ctx.webui.claim_upload.return_value = {'path': str(path)}
        ref_id = (await self.p.webui_upload_ref('upload-0'))['ref_id']
        self.assertEqual(self.p._comic_refs()[0]['name'], '')

        result = await self.p.webui_rename_ref(ref_id, '  麦麦角色立绘  ')
        self.assertTrue(result['renamed'])
        self.assertEqual(result['name'], '麦麦角色立绘')
        self.assertEqual(self.p._comic_refs()[0]['name'], '麦麦角色立绘')
        overview = await self.p.webui_comic_overview()
        self.assertEqual(overview['refs'][0]['name'], '麦麦角色立绘')

        self.assertTrue((await self.p.webui_rename_ref(ref_id, ''))['renamed'])
        self.assertEqual(self.p._comic_refs()[0]['name'], '')

        self.assertFalse((await self.p.webui_rename_ref('../stats.json', 'x'))['renamed'])
        self.assertFalse((await self.p.webui_rename_ref('0' * 16 + '.png', 'x'))['renamed'])
        self.assertFalse((await self.p.webui_rename_ref(ref_id, '坏\n名字'))['renamed'])
        long_name = '名' * 60
        self.assertEqual((await self.p.webui_rename_ref(ref_id, long_name))['name'], '名' * 40)

        await self.p.webui_rename_ref(ref_id, '待清理')
        self.assertTrue((await self.p.webui_delete_ref(ref_id))['deleted'])
        self.assertEqual(self.p._comic_ref_names(), {})

    async def test_rename_ref_survives_corrupt_sidecar(self):
        path = Path(self.temp.name) / 'upload-0.png'
        path.write_bytes(png_bytes('white'))
        self.p.ctx.webui.claim_upload.return_value = {'path': str(path)}
        ref_id = (await self.p.webui_upload_ref('upload-0'))['ref_id']
        (self.p._comic_refs_dir() / 'names.json').write_text('{broken', encoding='utf-8')
        self.assertEqual(self.p._comic_refs()[0]['name'], '')
        self.assertTrue((await self.p.webui_rename_ref(ref_id, '重建'))['renamed'])
        self.assertEqual(self.p._comic_refs()[0]['name'], '重建')

    async def test_album_file_stem_kind_and_day(self):
        self.assertEqual(self.p._album_file_stem('stream'), f'测试群-日报-{date.today().isoformat()}')
        self.assertEqual(self.p._album_file_stem('stream', '漫画', '2026-01-02'), '测试群-漫画-2026-01-02')
        self.assertEqual(self.p._album_file_stem('missing', '漫画', '2026-01-02'), '漫画-2026-01-02')

    async def test_comic_pipeline_album_upload_params(self):
        self.save_daily()
        ccfg = self.p._comic_cfg()
        ccfg.album_upload_enabled = True
        ccfg.album_name = '漫画专属相册'
        self.p._upload_report_to_album = AsyncMock()
        self.assertTrue((await self.p.webui_draw('123', DAY, 'four_panel'))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'succeeded')
        self.p._upload_report_to_album.assert_awaited_once()
        call = self.p._upload_report_to_album.await_args
        self.assertEqual(call.args[:2], ('stream', '123'))
        self.assertEqual(call.kwargs['stem'], f'测试群-漫画-{DAY}')
        self.assertEqual(call.kwargs['album_name_override'], '漫画专属相册')
        self.assertIs(call.kwargs['enabled'], True)

    async def test_comic_resend_skips_album(self):
        self.save_daily()
        meta = self.save_comic()
        self.p._comic_cfg().album_upload_enabled = True
        self.p._upload_report_to_album = AsyncMock()
        self.assertTrue((await self.p.webui_comic_resend('123', DAY, meta['revision']))['accepted'])
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'succeeded')
        self.p._upload_report_to_album.assert_not_awaited()

    async def test_comic_album_switch_independent_of_daily(self):
        acfg = self.p._album_cfg()
        acfg.album_upload_enabled = False
        acfg.album_strict_mode = False
        self.p._napcat_api_retry = Mock(return_value={'data': [{'album_id': 'a1', 'name': '默认相册'}]})
        self.p._napcat_api = Mock(return_value={'retcode': 0})
        await self.p._upload_report_to_album('stream', '123', png_base64())
        self.p._napcat_api_retry.assert_not_called()
        await self.p._upload_report_to_album('stream', '123', png_base64(),
                                             stem='测试群-漫画-x', enabled=True)
        self.p._napcat_api_retry.assert_called()
        uploads = [c for c in self.p._napcat_api.call_args_list if c.args[0] == 'upload_image_to_qun_album']
        self.assertTrue(uploads)
        self.assertEqual(uploads[0].args[1]['album_id'], 'a1')

    async def test_comic_album_name_override_strict(self):
        acfg = self.p._album_cfg()
        acfg.album_upload_enabled = False
        acfg.album_strict_mode = True
        self.p._napcat_api_retry = Mock(return_value={'data': [{'album_id': 'a9', 'name': '漫画相册'}]})
        self.p._napcat_api = Mock(return_value={'retcode': 0})
        await self.p._upload_report_to_album('stream', '123', png_base64(),
                                             album_name_override='漫画相册', enabled=True)
        uploads = [c for c in self.p._napcat_api.call_args_list if c.args[0] == 'upload_image_to_qun_album']
        self.assertTrue(uploads)
        self.assertEqual(uploads[0].args[1]['album_id'], 'a9')
        self.assertEqual(uploads[0].args[1]['album_name'], '漫画相册')

    async def test_reference_images_passed_to_submit(self):
        self.save_daily()
        self.p._comic_cfg().use_reference_images = True
        path = Path(self.temp.name) / 'ref.png'
        path.write_bytes(png_bytes())
        self.p.ctx.webui.claim_upload.return_value = {'path': str(path)}
        ref = await self.p.webui_upload_ref('upload-1')
        await self.p.webui_draw('123')
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'succeeded')
        submit = self.api.kwargs_for('submit')[0]
        self.assertEqual(len(submit['source_images']), 1)
        self.assertIn('参考附图', submit['prompt'])
        self.assertEqual(self.book_entry()['ref_ids'], [ref['ref_id']])

    async def test_auto_comic_gating(self):
        self.save_daily()
        ccfg = self.p._comic_cfg()
        ccfg.auto_after_daily = True
        ccfg.groups = ''
        await self.p._maybe_auto_comic('stream', DAY)
        await self.drain()
        self.assertEqual(self.p._jobs.snapshot(), [])
        ccfg.groups = '456'
        await self.p._maybe_auto_comic('stream', DAY)
        await self.drain()
        self.assertEqual(self.p._jobs.snapshot(), [])
        ccfg.groups = '123'
        ccfg.auto_after_daily = False
        await self.p._maybe_auto_comic('stream', DAY)
        await self.drain()
        self.assertEqual(self.p._jobs.snapshot(), [])

    async def test_auto_comic_submits_after_daily(self):
        self.save_daily()
        ccfg = self.p._comic_cfg()
        ccfg.auto_after_daily = True
        ccfg.groups = '123\n'
        await self.p._maybe_auto_comic('stream', DAY)
        await self.drain()
        job = self.operation()
        self.assertEqual((job['source'], job['status']), ('auto', 'succeeded'))
        self.assertTrue(self.p._report_store.comic_detail('123', DAY)['sent'])

    async def test_auto_comic_skips_without_archive_or_drawpic(self):
        ccfg = self.p._comic_cfg()
        ccfg.auto_after_daily = True
        ccfg.groups = '123'
        await self.p._maybe_auto_comic('stream', DAY)
        await self.drain()
        self.assertEqual(self.p._jobs.snapshot(), [])
        self.save_daily()
        self.api.available = False
        await self.p._maybe_auto_comic('stream', DAY)
        await self.drain()
        self.assertEqual(self.p._jobs.snapshot(), [])

    async def test_cmd_comic_gates_and_ack(self):
        kwargs = {'stream_id': 'stream', 'user_id': '10001',
                  'message': {'message_info': {'group_info': {'group_id': '123'}}}}
        self.p._cfg().report.command_admins = '999'
        handled, reason, _ = await self.p.cmd_comic(**kwargs)
        self.assertEqual((handled, reason), (True, '非管理员'))
        self.p._cfg().report.command_admins = ''
        self.p._cfg().report.chat_whitelist = '456'
        self.assertEqual((await self.p.cmd_comic(**kwargs))[1], '不在白名单')
        self.p._cfg().report.chat_whitelist = ''
        self.p._comic_cfg().enabled = False
        self.assertEqual((await self.p.cmd_comic(**kwargs))[1], '漫画未启用')
        self.p._comic_cfg().enabled = True
        self.assertEqual((await self.p.cmd_comic(**kwargs))[1], '缺少日报存档')
        self.save_daily()
        self.api.available = False
        self.p._drawpic_probe = None
        self.assertEqual((await self.p.cmd_comic(**kwargs))[1], '绘图插件不可用')
        self.api.available = True
        self.p._drawpic_probe = None
        self.api.task_gate = asyncio.Event()
        self.api.task_results = [{'task_id': 'task-1', 'status': 'running', 'error': None}]
        handled, reason, _ = await self.p.cmd_comic(**kwargs)
        self.assertEqual((handled, reason), (True, '漫画生成中'))
        self.assertEqual((await self.p.cmd_comic(**kwargs))[1], '任务忙碌')
        await self.p.webui_cancel('123')
        await self.wait_for_operation()
        self.assertEqual((self.operation()['source'], self.operation()['status']), ('command', 'cancelled'))

    async def test_resolve_analysis_names(self):
        resolved = module.GroupDailyAnalysisPlugin._resolve_analysis_names(ANALYSIS, {'10001': '小明'})
        self.assertEqual(resolved['quotes'][0]['sender'], '小明')
        self.assertEqual(resolved['quotes'][0]['content'], '小明 的金句')
        self.assertEqual(resolved['topics'][0]['detail'], '小明 主导了讨论')
        untouched = module.GroupDailyAnalysisPlugin._resolve_analysis_names(ANALYSIS, {})
        self.assertEqual(untouched['quotes'][0]['sender'], '[10001]')

    async def test_comic_overview_shape(self):
        self.save_comic()
        self.p._comic_book.record('comic-abcdef123456', '123', DAY, 'four_panel', 'p')
        self.p._comic_book.record('comic-fedcba654321', '123', DAY, 'four_panel', 'p')
        self.p._comic_book.update('comic-fedcba654321', status='completed', sent=True)
        overview = await self.p.webui_comic_overview()
        self.assertTrue(overview['enabled'])
        self.assertTrue(overview['drawpic_available'])
        self.assertEqual(overview['total'], 1)
        self.assertEqual(len(overview['styles']), len(module.COMIC_STYLES))
        self.assertEqual(overview['default_style'], 'four_panel')
        self.assertEqual([row['request_id'] for row in overview['recoverable']], ['comic-abcdef123456'])
        self.assertEqual(overview['groups'], [{'group_id': '123', 'group_name': '测试群'}])
        self.assertEqual(overview['operations'], [])
        self.assertLess(len(json.dumps(overview).encode()), 512 * 1024)
        self.p._comic_cfg().enabled = False
        self.p._drawpic_probe = None
        overview = await self.p.webui_comic_overview()
        self.assertFalse(overview['drawpic_available'])
        self.assertEqual(self.api.calls, [])

    async def test_failed_send_keeps_archive_resendable(self):
        self.save_daily()
        self.p.ctx.send.image.return_value = False
        await self.p.webui_draw('123')
        await self.wait_for_operation()
        self.assertEqual(self.operation()['status'], 'failed')
        detail = self.p._report_store.comic_detail('123', DAY)
        self.assertFalse(detail['sent'])
        self.assertEqual(self.book_entry()['status'], 'completed')
        self.assertFalse(self.book_entry()['sent'])
        self.p.ctx.send.image.return_value = True
        self.assertTrue((await self.p.webui_comic_resend('123', DAY, detail['revision']))['accepted'])
        await self.wait_for_operation()
        self.assertTrue(self.p._report_store.comic_detail('123', DAY)['sent'])

    async def test_failed_send_still_uploads_album(self):
        """回执失败（大图上传慢，协议端 15s 就判失败）时，仍应在图传完后补传相册。"""
        self.save_daily()
        ccfg = self.p._comic_cfg()
        ccfg.album_upload_enabled = True
        self.p.ctx.send.image.return_value = False
        self.p._upload_report_to_album = AsyncMock()
        with patch.object(type(self.p), '_ALBUM_AFTER_SEND_FAIL_DELAY_S', 0):
            self.assertTrue((await self.p.webui_draw('123'))['accepted'])
            await self.wait_for_operation()
            self.assertEqual(self.operation()['status'], 'failed')
            await self.drain()
        call = self.p._upload_report_to_album.await_args
        self.assertEqual(call.args[:2], ('stream', '123'))
        self.assertEqual(call.kwargs['stem'], f'测试群-漫画-{DAY}')
        self.assertIs(call.kwargs['enabled'], True)

    async def test_failed_send_album_off_skips_upload(self):
        self.save_daily()
        self.p._comic_cfg().album_upload_enabled = False
        self.p.ctx.send.image.return_value = False
        self.p._upload_report_to_album = AsyncMock()
        self.assertTrue((await self.p.webui_draw('123'))['accepted'])
        await self.wait_for_operation()
        await self.drain()
        self.p._upload_report_to_album.assert_not_awaited()

    async def test_comic_send_blob_compresses_large_image(self):
        im = Image.frombytes('RGB', (160, 160), os.urandom(160 * 160 * 3))
        buf = io.BytesIO()
        im.save(buf, 'PNG')
        png = buf.getvalue()
        with patch.object(type(self.p), '_COMIC_JPEG_THRESHOLD_B', 1000):
            out = self.p._comic_send_blob(png)
        self.assertEqual(out[:2], b'\xff\xd8')
        self.assertLess(len(out), len(png))
        small = png_bytes('white')
        self.assertIs(self.p._comic_send_blob(small), small)

    async def test_comic_pipeline_sends_compressed_blob(self):
        self.save_daily()
        marker = b'\xff\xd8compressed'
        with patch.object(self.p, '_comic_send_blob', return_value=marker):
            self.assertTrue((await self.p.webui_draw('123'))['accepted'])
            await self.wait_for_operation()
        self.p.ctx.send.image.assert_awaited_once_with(base64.b64encode(marker).decode('ascii'), 'stream')


if __name__ == '__main__':
    unittest.main()