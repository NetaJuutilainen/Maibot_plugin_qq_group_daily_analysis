"""v1.8.0 bluefish（深夜潜航 · 鲸鱼娘）主题回归测试。

验证注册表、UI 选项、水印混合模式、全量静态 WebP/SVG 离线内联、
空板块/无质量分析回退，以及多天/周报横幅注入。
"""
import re
import sys
import tempfile
import typing
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

root = Path(__file__).resolve().parents[1]
spec = spec_from_file_location("daily_analysis_bluefish", root / "plugin.py", submodule_search_locations=[str(root)])
module = module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


def _base_context():
    return {
        "day": "2026-12-12",
        "chat_name": "深夜代码交流群",
        "message_count": 320,
        "participant_count": 12,
        "emoji_count": 45,
        "total_characters": 8900,
        "most_active_period": "22点 ~ 24点",
        "chart_data": [{"hour": h, "count": h * 2, "percentage": min(100, h * 4)} for h in range(24)],
        "sample": [{"u": "1001", "n": "海风汐", "t": "这是一条用于回归测试的群聊消息。"}],
        "avatars": {"1001": "data:image/png;base64,iVBORw0KGgo="},
        "user_names": {"1001": "海风汐", "1002": "守灯人"},
        "user_stats": {},
    }


def _rich_analysis():
    return {
        "topics": [
            {
                "topic": "深夜重构与玻璃拟态",
                "contributors": ["1001", "1002"],
                "detail": "[1001] 提出了深海方案，[1002] 做了验收。",
            },
        ],
        "titles": [
            {
                "user_id": "1001",
                "name": "海风汐",
                "title": "深渊守灯架构师",
                "mbti": "INTJ",
                "reason": "把 47 个素材全部优化到毫秒加载。",
            },
        ],
        "quotes": [
            {
                "sender": "[1001]",
                "content": "调完这最后一行就去睡觉。",
                "reason": "结果 [1001] 凌晨两点还在提交代码。",
            },
        ],
        "quality": {
            "title": "今日深海群聊观测报告",
            "subtitle": "深夜代码交流群 · 2026-12-12",
            "summary": "讨论紧凑而有温度。",
            "dimensions": [
                {"name": "技术密度", "percentage": 88, "comment": "干货充足。"},
                {"name": "互动默契", "percentage": 94, "comment": "零冷场。"},
            ],
        },
    }


class BluefishThemeTest(unittest.TestCase):
    def _plugin(self):
        p = module.GroupDailyAnalysisPlugin()
        p._plugin_config_instance = module.DailyAnalysisConfig()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        p._ctx = SimpleNamespace(
            logger=Mock(),
            call_capability=Mock(),
            paths=SimpleNamespace(data_dir=Path(temp.name)),
        )
        return p

    def test_bluefish_registered_everywhere(self):
        self.assertIn("bluefish", module.THEME_REGISTRY)
        self.assertEqual(module.THEME_REGISTRY["bluefish"]["dir"], "bluefish")
        self.assertIn("bluefish", typing.get_args(module.THEME_KEYS))
        self.assertEqual(module.GroupDailyAnalysisPlugin._WATERMARK_BLEND.get("bluefish"), "screen")
        choices = module.GroupDailyAnalysisPlugin._SECTION_META["report"]["fields"]["daily_theme"]["choices"]
        self.assertIn("bluefish", choices)

    def test_bluefish_offline_inlining_and_watermark_blend(self):
        p = self._plugin()
        p._profile_image_cache["https://example.invalid/wm.png"] = "data:image/png;base64,QUFB"
        # 构造带 profile_image 的称号项，验证 screen 水印混合模式
        orig_resolve = p._resolve_profile_info
        def fake_resolve(mbti, mode):
            res = orig_resolve(mbti, mode)
            res["profile_image"] = "data:image/png;base64,QUFB"
            return res

        p._resolve_profile_info = fake_resolve
        raw = p._render_daily(_base_context(), _rich_analysis(), "bluefish")
        final = p._inline_static_assets(raw)

        # 所有 assets/bluefish/ 必须全部内联，零残留、零空白像素兜底
        self.assertEqual(re.findall(r"assets/bluefish/[^\s\"')]+", final), [])
        self.assertNotIn(module.GroupDailyAnalysisPlugin._BLANK_PIXEL_URI, final)
        self.assertIn("data:image/webp;base64,", final)
        self.assertIn("data:image/svg+xml;base64,", final)
        # 暗色主题水印必须打上 profile-wm 且使用 screen 混合
        self.assertIn('class="profile-wm"', final)
        self.assertIn("img.profile-wm { mix-blend-mode: screen; }", final)
        # 提及胶囊（_render_mentions 内联胶囊）与观测板块正常输出
        self.assertIn("display:inline-flex", final)
        self.assertIn("今日深海群聊观测报告", final)
        # 零阻塞外链字体
        self.assertEqual(re.findall(r"<link[^>]*fonts\.loli\.net/css2", final, flags=re.S | re.I), [])
        # 6 张 3:2 场景图通过 --sc-img 共享单份内联数据，不得重复编码（大型 webp data URI 均只出现 1 次）
        large_webps = [u for u in re.findall(r"data:image/webp;base64,[A-Za-z0-9+/=]+", final) if len(u) > 150_000]
        self.assertGreaterEqual(len(large_webps), 6)
        self.assertEqual(len(large_webps), len(set(large_webps)), "大型场景 WebP 不应在内联 HTML 中重复出现")

    def test_bluefish_empty_sections_and_multiday_banner(self):
        p = self._plugin()
        ctx = _base_context()
        ctx["report_kind"] = "weekly"
        ctx["window_days"] = 7
        ctx["coverage_note"] = "覆盖 7 天（含 6 天活跃记录）"
        ctx["strategy_label"] = "存档优先"
        analysis = {"topics": [], "titles": [], "quotes": [], "quality": None}

        raw = p._render_daily(ctx, analysis, "bluefish")
        final = p._inline_static_assets(raw)

        self.assertEqual(re.findall(r"assets/bluefish/[^\s\"')]+", final), [])
        self.assertNotIn(module.GroupDailyAnalysisPlugin._BLANK_PIXEL_URI, final)
        # 无 quality 时隐藏 -2000m 观测板块（HTML section 不渲染）
        self.assertNotIn('<section class="zone zone-obs"', final)
        self.assertNotIn("深潜观测报告</h2>", final)
        # 空状态兜底文案正常显示
        self.assertIn("今天没有捕获到高光碎片", final)
        self.assertIn("今天还没有群友获得称号", final)
        self.assertIn("今天太淡定，没有名言诞生", final)
        # 周报横幅成功注入
        self.assertIn("multiday-meta-banner", final)
        self.assertIn("群聊周报", final)


if __name__ == "__main__":
    unittest.main()
