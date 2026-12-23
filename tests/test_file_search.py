import asyncio
import dataclasses
import json
import logging
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


def _install_import_stubs():
    pydantic = types.ModuleType("pydantic")
    pydantic.Field = lambda *, default_factory: dataclasses.field(
        default_factory=default_factory
    )
    pydantic_dataclasses = types.ModuleType("pydantic.dataclasses")
    pydantic_dataclasses.dataclass = dataclasses.dataclass

    class FunctionTool:
        def __class_getitem__(cls, _item):
            return cls

    class ContextWrapper:
        def __class_getitem__(cls, _item):
            return cls

    class Star:
        pass

    modules = {
        "pydantic": pydantic,
        "pydantic.dataclasses": pydantic_dataclasses,
        "astrbot": types.ModuleType("astrbot"),
        "astrbot.api": types.ModuleType("astrbot.api"),
        "astrbot.core": types.ModuleType("astrbot.core"),
        "astrbot.core.agent": types.ModuleType("astrbot.core.agent"),
        "astrbot.core.agent.run_context": types.ModuleType(
            "astrbot.core.agent.run_context"
        ),
        "astrbot.core.agent.tool": types.ModuleType("astrbot.core.agent.tool"),
        "astrbot.core.astr_agent_context": types.ModuleType(
            "astrbot.core.astr_agent_context"
        ),
    }
    modules["astrbot.api"].AstrBotConfig = dict
    modules["astrbot.api"].logger = logging.getLogger("test")
    modules["astrbot.api"].star = types.SimpleNamespace(
        Star=Star, Context=type("Context", (), {})
    )
    modules["astrbot.core.agent.run_context"].ContextWrapper = ContextWrapper
    modules["astrbot.core.agent.tool"].FunctionTool = FunctionTool
    modules["astrbot.core.agent.tool"].ToolExecResult = object
    modules["astrbot.core.astr_agent_context"].AstrAgentContext = type(
        "AstrAgentContext", (), {}
    )
    sys.modules.update(modules)


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO.parent))
_install_import_stubs()
from astrbot_plugin_self_file_search import main  # noqa: E402


class Plugin:
    def __init__(self, root):
        self.config = {
            "sources": [{"name": "test", "path": str(root), "enabled": True}],
            "include_astrbot": False,
        }
        self.kv_ready = False


class FileSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.plugin = Plugin(self.root)
        self.search = main.SelfSearchTool(plugin_ref=self.plugin)
        self.glob = main.SelfGlobTool(plugin_ref=self.plugin)

    async def asyncTearDown(self):
        self.tempdir.cleanup()

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    async def call_search(self, pattern, **kwargs):
        return await self.search.call(None, source="test", pattern=pattern, **kwargs)

    async def test_relative_path_and_basename_globs(self):
        self.write("versions/lang_23350/Thing.json", '"name": "橡皮鸭"\n')
        self.write("other/Thing.json", '"name": "other"\n')

        relative = await self.call_search(
            "橡皮鸭", file_glob="versions/lang_23350/Thing.json"
        )
        basename = await self.call_search("橡皮鸭", file_glob="Thing.json")
        windows_path = await self.call_search(
            "橡皮鸭", file_glob=r"versions\lang_23350\Thing.json"
        )

        self.assertIn("命中 1 行", relative)
        self.assertIn("versions/lang_23350/Thing.json:1", relative)
        self.assertIn("命中 1 行", basename)
        self.assertIn("versions/lang_23350/Thing.json:1", windows_path)

    async def test_comma_separated_globs(self):
        self.write("Thing.json", "needle json\n")
        self.write("Code.cs", "needle cs\n")
        self.write("Notes.txt", "needle txt\n")

        result = await self.call_search("needle", file_glob="*.xlsx, *.json,*.cs")

        self.assertIn("Thing.json:1", result)
        self.assertIn("Code.cs:1", result)
        self.assertNotIn("Notes.txt", result)

    async def test_zero_candidates_and_content_miss_are_distinct(self):
        self.write("Thing.json", "actual\n")

        no_files = await self.call_search("needle", file_glob="Missing.json")
        no_content = await self.call_search("needle", file_glob="Thing.json")

        self.assertIn("没有候选文件", no_files)
        self.assertIn("文件内无命中", no_content)
        self.assertIn("1/1 个候选文件", no_content)

    async def test_pipe_pattern_zero_hit_reports_a_verified_regex_retry(self):
        self.write("Code.cs", "alpha\nbeta\n")

        result = await self.call_search("alpha|beta")

        self.assertIn("文件内无命中", result)
        self.assertIn("搜索纠错", result)
        self.assertIn("正则预检发现 2 行", result)
        self.assertIn("下一步", result)
        self.assertIn("is_regex=true", result)
        self.assertIn("候选预览", result)
        self.assertIn("Code.cs:1: alpha", result)

    async def test_escaped_regex_zero_hit_reports_a_verified_regex_retry(self):
        self.write("Code.cs", "GainAbility(\n")

        result = await self.call_search(r"GainAbility\(")

        self.assertIn("正则预检发现 1 行", result)
        self.assertIn("is_regex=true", result)
        self.assertIn("Code.cs:1: GainAbility(", result)

    async def test_invalid_regex_does_not_recommend_blind_retry(self):
        self.write("Code.cs", "SetBase(2\nquality\n")

        result = await self.call_search("SetBase(2|ModBase(2|quality")

        self.assertIn("正则预检失败", result)
        self.assertIn("不要直接设置 is_regex=true", result)
        self.assertIn("候选拆分预检发现 2 行", result)
        self.assertIn("Code.cs:1: SetBase(2", result)
        self.assertIn("候选预览", result)

    async def test_valid_regex_without_candidate_reports_no_preview(self):
        self.write("Code.cs", "alpha\nbeta\n")

        result = await self.call_search("gamma|delta")

        self.assertIn("正则预检也未发现候选", result)
        self.assertIn("is_regex=true", result)
        self.assertNotIn("候选预览", result)

    async def test_correction_respects_case_sensitive(self):
        self.write("Code.cs", "Alpha\n")

        result = await self.call_search("alpha|beta", case_sensitive=True)

        self.assertIn("正则预检也未发现候选", result)
        self.assertNotIn("Code.cs:1", result)

    async def test_invalid_alternative_preview_respects_case_sensitive(self):
        self.write("Code.cs", "SetBase(2\nquality\n")

        result = await self.call_search("setbase(2|quality", case_sensitive=True)

        self.assertIn("正则预检失败", result)
        self.assertIn("Code.cs:2: quality", result)
        self.assertNotIn("Code.cs:1", result)

    async def test_pipe_correction_stays_silent_when_not_applicable(self):
        self.write("Code.cs", "alpha|beta\n")

        literal_hit = await self.call_search("alpha|beta")
        regex_miss = await self.call_search("gamma|delta", is_regex=True)
        plain_miss = await self.call_search("gamma")
        no_candidates = await self.call_search("alpha|beta", file_glob="Missing.cs")

        self.assertIn("命中 1 行", literal_hit)
        self.assertNotIn("[搜索纠错]", literal_hit)
        self.assertNotIn("[搜索纠错]", regex_miss)
        self.assertNotIn("[搜索纠错]", plain_miss)
        self.assertIn("没有候选文件", no_candidates)
        self.assertNotIn("[搜索纠错]", no_candidates)

    async def test_pipe_correction_stays_silent_on_incomplete_scan(self):
        self.write("a.cs", "alpha\n")
        self.write("b.cs", "beta\n")
        original = main.MAX_SCAN_FILES
        main.MAX_SCAN_FILES = 1
        try:
            result = await self.call_search("alpha|beta")
        finally:
            main.MAX_SCAN_FILES = original

        self.assertIn("扫描不完整", result)
        self.assertNotIn("搜索纠错", result)

    async def test_matching_hits_stop_at_search_limit(self):
        self.write("many.cs", "needle\n" * 5)
        self.write("other.cs", "needle\n" * 5)
        original = main.MAX_SEARCH_HITS
        main.MAX_SEARCH_HITS = 3
        try:
            result = await self.call_search("needle", mode="count")
        finally:
            main.MAX_SEARCH_HITS = original

        self.assertIn("共 3 处", result)
        self.assertIn("结果可能不全", result)

    async def test_oversized_file_makes_correction_scan_incomplete(self):
        self.write("large.cs", "alpha\n")
        original = main.MAX_FILE_BYTES
        main.MAX_FILE_BYTES = 1
        try:
            result = await self.call_search("alpha|beta", file_glob="large.cs")
        finally:
            main.MAX_FILE_BYTES = original

        self.assertIn("扫描不完整", result)
        self.assertNotIn("[搜索纠错]", result)

    async def test_read_failure_makes_correction_scan_incomplete(self):
        self.write("unreadable.cs", "alpha\n")

        with patch.object(main, "_read_lines", return_value=([], None)):
            result = await self.call_search("alpha|beta", file_glob="unreadable.cs")

        self.assertIn("扫描不完整", result)
        self.assertNotIn("[搜索纠错]", result)

    async def test_complex_regex_shapes_skip_regex_preview(self):
        self.write("Code.cs", "ABC\n123\n")

        for pattern in ("[A-Z]", r"\d+", r"(a+)+$"):
            with self.subTest(pattern=pattern):
                result = await self.call_search(pattern, file_glob="Code.cs")
                self.assertIn("复杂正则未执行安全候选预检", result)
                self.assertNotIn("[候选预览", result)
                plan = main._search_correction_plan(pattern, False)
                self.assertIsNotNone(plan)
                self.assertFalse(plan.preview_regexes)

    async def test_escaped_pipe_and_literal_candidate_are_split_safely(self):
        self.write("Code.cs", "foo|\nbar\n")

        result = await self.call_search(r"foo\||bar", file_glob="Code.cs")

        self.assertIn("正则预检发现 2 行", result)
        self.assertIn("Code.cs:1: foo|", result)
        self.assertIn("Code.cs:2: bar", result)

    async def test_invalid_regex_preview_unescapes_literal_candidates(self):
        self.write("Code.cs", "GainAbility(\n")

        result = await self.call_search(r"GainAbility\(|SetBase(2", file_glob="Code.cs")

        self.assertIn("正则预检失败", result)
        self.assertIn("候选拆分预检发现 1 行", result)
        self.assertIn("Code.cs:1: GainAbility(", result)

    async def test_case_insensitive_preview_matches_retry_semantics(self):
        self.write("Code.cs", "Straße\n")

        result = await self.call_search("STRASSE|other", file_glob="Code.cs")

        self.assertIn("正则预检也未发现候选", result)
        self.assertNotIn("Straße", result)

    async def test_correction_total_continues_after_preview_cap(self):
        for index in range(30):
            self.write(f"candidate-{index:02}.cs", "alpha\n")

        result = await self.call_search("alpha|beta")
        files = await self.call_search("alpha|beta", mode="files")

        self.assertIn("正则预检发现 30 行", result)
        self.assertIn("候选预览已封顶", result)
        self.assertIn("正则预检发现 30 个文件", files)

    async def test_incomplete_empty_result_is_not_definitive(self):
        self.write("Thing.json", "needle\n")
        original = main.SEARCH_TIMEOUT_SECONDS
        main.SEARCH_TIMEOUT_SECONDS = -1
        try:
            result = await self.call_search("needle", file_glob="Thing.json")
        finally:
            main.SEARCH_TIMEOUT_SECONDS = original

        self.assertIn("扫描不完整", result)
        self.assertIn("尚不能确定", result)

    async def test_offset_beyond_results_reports_page_state(self):
        self.write("Thing.json", "needle\n")

        result = await self.call_search("needle", offset=1)

        self.assertIn("本页无内容", result)
        self.assertIn("offset", result)

    async def test_regex_operators_need_the_explicit_flag(self):
        self.write("Code.cs", "foo\nbar\nfoo|bar\n")

        literal = await self.call_search("foo|bar", file_glob="Code.cs")
        regex = await self.call_search("foo|bar", file_glob="Code.cs", is_regex=True)

        self.assertIn("命中 1 行", literal)
        self.assertIn("Code.cs:3", literal)
        self.assertNotIn("Code.cs:1", literal)
        self.assertIn("命中 3 行", regex)
        self.assertIn("Code.cs:1", regex)
        self.assertIn("Code.cs:2", regex)

    async def test_glob_supports_relative_paths_and_multiple_patterns(self):
        self.write("versions/lang_23350/Thing.json", "{}\n")
        self.write("versions/lang_23350/Chara.json", "{}\n")
        self.write("other/Thing.json", "{}\n")

        result = await self.glob.call(
            None,
            source="test",
            pattern="versions/lang_23350/Thing.json,versions/lang_23350/Chara.json",
        )

        self.assertIn("匹配 2 个文件", result)
        self.assertIn("versions/lang_23350/Thing.json", result)
        self.assertIn("versions/lang_23350/Chara.json", result)
        self.assertNotIn("other/Thing.json", result)


class ReadRangeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "Code.cs").write_text(
            "".join(f"line {number}\n" for number in range(1, 1001)), encoding="utf-8"
        )
        self.tool = main.SelfReadTool(plugin_ref=Plugin(self.root))

    async def read(self, **kwargs):
        return await self.tool.call(None, source="test", path="Code.cs", **kwargs)

    async def test_complete_explicit_range_has_only_path_and_numbered_content(self):
        result = await self.read(start_line=315, end_line=365)
        expected = "[test] Code.cs\n" + "".join(
            f"{number}: line {number}\n" for number in range(315, 366)
        )

        self.assertEqual(result, expected)

    async def test_truncated_explicit_range_keeps_its_requested_end(self):
        result = await self.read(start_line=315, end_line=365, max_chars=30)

        self.assertIn("315: line 315\n316: line 316\n", result)
        self.assertIn("start_line=317&end_line=365", result)
        self.assertNotIn("共 1000 行", result)
        self.assertNotIn("还剩", result)

    async def test_negative_end_line_is_also_a_bounded_range(self):
        result = await self.read(start_line=998, end_line=-2)

        self.assertEqual(result, "[test] Code.cs\n998: line 998\n999: line 999\n")

    async def test_completed_batch_ranges_have_no_partial_or_range_headers(self):
        result = await self.tool.call(
            None,
            source="test",
            files=[
                {"path": "Code.cs", "start_line": 315, "end_line": 315},
                {"path": "Code.cs", "start_line": 365, "end_line": 365},
            ],
        )

        self.assertIn("315: line 315", result)
        self.assertIn("365: line 365", result)
        for redundant in ("共 1000 行", "显示", "Partial", "续读", "还剩"):
            self.assertNotIn(redundant, result)

    async def test_unbounded_read_keeps_file_paging_hints(self):
        result = await self.read(start_line=315, max_chars=30)

        self.assertIn("共 1000 行", result)
        self.assertIn("显示 315-316 行", result)
        self.assertIn("start_line=317&end_line=1000", result)

    async def test_real_output_limit_resumes_at_first_undelivered_line(self):
        (self.root / "a.txt").write_text("x\n" * 3000, encoding="utf-8")
        for batch in (False, True):
            for end in (None, 3000, 4000):
                with self.subTest(batch=batch, end=end):
                    start = 1
                    for _ in range(3):
                        entry = {"path": "a.txt", "start_line": start}
                        if end is not None:
                            entry["end_line"] = end
                        args = {"files": [entry]} if batch else entry
                        page = await self.tool.call(
                            None, source="test", max_chars=16000, **args
                        )
                        self.assertLessEqual(len(page), 16000)
                        numbers = [int(n) for n in re.findall(r"(?m)^(\d+): x$", page)]
                        self.assertTrue(numbers, page[:200])
                        self.assertEqual(numbers, list(range(start, numbers[-1] + 1)))
                        if numbers[-1] == 3000:
                            self.assertNotIn("续读", page)
                            if end == 4000:
                                self.assertIn("已到文件末尾", page)
                            break
                        self.assertIn(f"start_line={numbers[-1] + 1}", page)
                        if end is None:
                            self.assertIn(f"显示 {start}-{numbers[-1]} 行", page)
                        else:
                            self.assertIn(f"&end_line={end}", page)
                        if batch:
                            self.assertIn("Partial", page)
                        start = numbers[-1] + 1
                    else:
                        self.fail("续读未能到达文件末尾")

    async def test_batch_reserves_resume_for_item_blocked_by_output_only(self):
        (self.root / "a.txt").write_text("x\n" * 3000, encoding="utf-8")
        files = [
            {"path": "a.txt"},
            {"path": "Code.cs", "start_line": 17, "max_chars": 500},
        ]
        result = await self.tool.call(None, source="test", files=files, max_chars=32000)
        self.assertIn("1: x\n", result)
        self.assertIn("#2 Code.cs（续读 start_line=17）", result)
        self.assertNotIn("max_chars 预算不足", result)
        self.assertLessEqual(len(result), 16000)

    async def test_global_output_cap_does_not_invent_an_end_of_file_target(self):
        with patch.object(main, "SEARCH_OUTPUT_CAP", 200):
            result = await self.read(start_line=315, end_line=365)

        self.assertIn("输出超限", result)
        self.assertIn("保持原终点", result)
        self.assertNotIn("end_line=1000", result)


class ReadRangeValidationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "Code.cs").write_text(
            "".join(f"line {number}\n" for number in range(1, 101)), encoding="utf-8"
        )
        (self.root / "Recipe.cs").write_text(
            "".join(f"int r{number};\n" for number in range(1, 1091)) + "}\n",
            encoding="utf-8",
        )
        (self.root / "Card.cs").write_text(
            "".join(f"c{number}\n" for number in range(1, 3001)), encoding="utf-8"
        )
        (self.root / "FactionBranch.cs").write_text(
            "".join(f"f{number}\n" for number in range(1, 1000)), encoding="utf-8"
        )
        (self.root / "one.cs").write_text("only\n", encoding="utf-8")
        (self.root / "empty.cs").write_text("", encoding="utf-8")
        self.tool = main.SelfReadTool(plugin_ref=Plugin(self.root))

    async def read(self, path="Code.cs", **kwargs):
        kwargs.setdefault("path", path)
        return await self.tool.call(None, source="test", **kwargs)

    @staticmethod
    def numbered_lines(text):
        return re.findall(r"(?m)^\s*\d+:.*$", text)

    async def test_three_online_invalid_ranges_return_errors_not_content(self):
        r1 = await self.read("Recipe.cs", start_line=5335, end_line=5355)
        self.assertEqual(self.numbered_lines(r1), [])
        self.assertNotIn("1091: }", r1)
        self.assertIn("1091", r1)
        self.assertIn("超出", r1)

        r2 = await self.read("Card.cs", start_line=2351, end_line=362)
        self.assertEqual(self.numbered_lines(r2), [])
        self.assertIn("3000", r2)
        self.assertIn("end_line", r2)

        r3 = await self.read("FactionBranch.cs", start_line=845, end_line=840)
        self.assertEqual(self.numbered_lines(r3), [])
        self.assertIn("end_line", r3)

    async def test_empty_single_same_bounds_and_last_line(self):
        empty = await self.read("empty.cs")
        self.assertIn("空文件", empty)
        self.assertIn("共 0 行", empty)
        self.assertNotIn("1-0", empty)
        self.assertNotIn("error", empty)

        empty_neg = await self.read("empty.cs", start_line=1, end_line=-1)
        self.assertIn("空文件", empty_neg)
        self.assertNotIn("end_line", empty_neg)

        one = await self.read("one.cs", start_line=1, end_line=1)
        self.assertEqual(one, "[test] one.cs\n1: only\n")
        one_neg = await self.read("one.cs", end_line=-1)
        self.assertEqual(one_neg, "[test] one.cs\n1: only\n")

        same = await self.read(start_line=10, end_line=10)
        self.assertEqual(same, "[test] Code.cs\n10: line 10\n")
        last = await self.read(start_line=100, end_line=-1)
        self.assertEqual(last, "[test] Code.cs\n100: line 100\n")
        tail = await self.read(start_line=95, end_line=-1)
        self.assertIn("95: line 95\n", tail)
        self.assertIn("100: line 100\n", tail)
        self.assertNotIn("续读", tail)

    async def test_negative_end_below_one_and_zero_or_bad_types_rejected(self):
        below = await self.read(start_line=5, end_line=-120)
        self.assertEqual(self.numbered_lines(below), [])
        self.assertIn("end_line", below)

        for bad_start in (0, -2, "10", "", True, 1.5):
            with self.subTest(start_line=bad_start):
                result = await self.read(start_line=bad_start, end_line=5)
                self.assertEqual(self.numbered_lines(result), [])
                self.assertIn("共 100 行", result)

        for bad_end in (0, "abc", "", True, -500):
            with self.subTest(end_line=bad_end):
                result = await self.read(start_line=1, end_line=bad_end)
                self.assertEqual(self.numbered_lines(result), [])
                self.assertIn("共 100 行", result)
                self.assertIn("end_line", result)

        omitted_start = await self.read(end_line=-1)
        self.assertEqual(len(self.numbered_lines(omitted_start)), 100)

    async def test_cross_eof_returns_intersection_with_note_and_no_continuation(self):
        result = await self.read("one.cs", start_line=1, end_line=50)
        self.assertIn("1: only\n", result)
        self.assertIn("已到文件末尾", result)
        self.assertIn("共 1 行", result)
        self.assertNotIn("续读", result)

        tail = await self.read(start_line=95, end_line=500)
        self.assertEqual(len(self.numbered_lines(tail)), 6)
        self.assertIn("100: line 100\n", tail)
        self.assertIn("已到文件末尾", tail)
        self.assertNotIn("续读", tail)

    async def test_budget_too_small_for_first_line_is_explicit(self):
        result = await self.read(start_line=1, end_line=5, max_chars=5)
        self.assertEqual(self.numbered_lines(result), [])
        self.assertIn("预算不足", result)
        self.assertNotIn("start_line=2&", result)

    async def test_path_files_mutex_and_non_empty_bounds(self):
        both = await self.tool.call(
            None,
            source="test",
            path="Code.cs",
            files=[{"path": "Code.cs"}],
        )
        self.assertTrue(both.startswith("error:"))
        self.assertEqual(self.numbered_lines(both), [])

        for bad_files in ([], 0, "x.cs", [{"path": "Code.cs"}] * 9):
            with self.subTest(files=bad_files):
                result = await self.tool.call(None, source="test", files=bad_files)
                self.assertTrue(result.startswith("error:"), result)

        empty_with_path = await self.tool.call(
            None, source="test", path="Code.cs", files=[]
        )
        self.assertTrue(empty_with_path.startswith("error:"))

        for count in (1, 8):
            ok = await self.tool.call(
                None,
                source="test",
                files=[{"path": "Code.cs", "start_line": 1, "end_line": 1}] * count,
            )
            self.assertEqual(len(self.numbered_lines(ok)), count)
            self.assertNotIn("error:", ok)

    async def test_batch_isolates_errors_and_reports_failed_indices_and_paths(self):
        result = await self.tool.call(
            None,
            source="test",
            files=[
                {"path": "Code.cs", "start_line": 2, "end_line": 3},
                {"path": "Code.cs", "start_line": 500, "end_line": 600},
                {"path": "Code.cs", "start_line": 9, "end_line": 5},
                {"path": "missing.cs"},
                {"path": "Code.cs", "start_line": "abc", "end_line": 5},
                {},
                {"path": "Code.cs", "start_line": 10, "end_line": 20, "max_chars": 25},
            ],
        )
        self.assertIn("[1/7] Code.cs\n2: line 2\n3: line 3", result)
        for idx in range(2, 7):
            self.assertIn(f"[{idx}/7]", result)
            self.assertIn(f"#{idx} ", result)
        self.assertIn("部分项未返回", result)
        self.assertIn("missing.cs", result)
        self.assertIn("10: line 10\n", result)
        self.assertIn("Partial", result)
        self.assertNotIn(str(self.root), result)

    async def test_oserror_message_does_not_leak_root_directory(self):
        real_open = open
        target = os.path.realpath(self.root / "Code.cs")
        target_norm = os.path.normcase(target)
        root_real = os.path.realpath(str(self.root))

        def fake_open(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)) and (
                os.path.normcase(os.path.realpath(str(file))) == target_norm
            ):
                raise OSError(13, "Permission denied", target)
            return real_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=fake_open):
            result = await self.read("Code.cs", start_line=1, end_line=3)
        self.assertIn("读取失败", result)
        self.assertIn("Permission denied", result)
        self.assertNotIn(target, result)
        self.assertNotIn(str(self.root), result)
        self.assertNotIn(root_real, result)


class SearchPaginationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.plugin = Plugin(self.root)
        self.tool = main.SelfSearchTool(plugin_ref=self.plugin)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_hits(self, rel, total_lines, hit_lines):
        lines = [
            f"needle {i:02d}\n" if i in hit_lines else f"pad{i:02d}\n"
            for i in range(1, total_lines + 1)
        ]
        self.write(rel, "".join(lines))

    @staticmethod
    def hit_positions(text):
        return [
            (rel, int(ln))
            for rel, ln in re.findall(
                r"(?m)^([^\s:]+):(\d+)(?:: | \[仅保留命中位置\])", text
            )
        ]

    async def walk_pages(self, pattern, **kwargs):
        collected = []
        texts = []
        offset = kwargs.pop("offset", 0)
        for _ in range(200):
            text = await self.tool.call(
                None, source="test", pattern=pattern, offset=offset, **kwargs
            )
            texts.append(text)
            collected.extend(self.hit_positions(text))
            m = re.search(r"offset=(\d+)(?: 起| 继续)", text)
            if not m:
                return collected, texts
            nxt = int(m.group(1))
            self.assertGreater(nxt, offset, "分页偏移没有前进，可能原地重复")
            offset = nxt
        self.fail("分页未能收敛")

    async def test_context_paging_uses_hit_lines_for_offset_limit_and_remain(self):
        self.write_hits("p.cs", 60, {5, 15, 25, 35, 45, 55})
        result = await self.tool.call(
            None,
            source="test",
            pattern="needle",
            context_lines=2,
            max_matches=2,
            offset=1,
        )
        self.assertEqual(self.hit_positions(result), [("p.cs", 15), ("p.cs", 25)])
        self.assertIn("还剩 3 条", result)
        self.assertIn("offset=3 起", result)
        self.assertIn("p.cs-14- pad14", result)

    async def test_adjacent_and_cross_file_pages_never_drop_repeat_or_pass_eof(self):
        self.write_hits("a.cs", 40, {1, 2, 3, 12, 13, 39, 40})
        self.write_hits("b.cs", 25, {1, 5, 6, 7, 24, 25})
        full = await self.tool.call(
            None, source="test", pattern="needle", max_matches=100
        )
        expected = self.hit_positions(full)
        self.assertEqual(len(expected), 13)

        for ctx in (0, 1, 2, 4):
            for limit in (1, 2, 3, 7):
                with self.subTest(ctx=ctx, limit=limit):
                    got, pages = await self.walk_pages(
                        "needle", context_lines=ctx, max_matches=limit
                    )
                    self.assertEqual(got, expected)
                    joined = "\n".join(pages)
                    for rel, total in (("a.cs", 40), ("b.cs", 25)):
                        self.assertNotIn(f"{rel}-0-", joined)
                        self.assertNotIn(f"{rel}-{total + 1}-", joined)
                        self.assertNotIn(f"{rel}-{total + 2}-", joined)
                    last_page = pages[-1]
                    self.assertNotIn("还剩", last_page)

    async def test_budget_cut_keeps_whole_hits_and_exact_next_offset(self):
        self.write_hits("a.cs", 60, {2, 10, 11, 30, 31, 58})
        self.write_hits("b.cs", 60, {5, 6, 20, 45, 46, 59})
        full = await self.tool.call(
            None, source="test", pattern="needle", max_matches=100
        )
        expected = self.hit_positions(full)
        self.assertEqual(len(expected), 12)

        for cap in (340, 460, 680):
            with self.subTest(cap=cap):
                with patch.object(main, "SEARCH_OUTPUT_CAP", cap):
                    got, pages = await self.walk_pages(
                        "needle", context_lines=3, max_matches=20
                    )
                    self.assertEqual(got, expected)
                    for page in pages:
                        self.assertLessEqual(len(page), cap)
                        self.assertTrue(page.endswith("）") or "needle" in page)
                    self.assertTrue(
                        any("输出超限截断" in p or "已缩上下文" in p for p in pages)
                    )

    async def test_only_context_exceeds_budget_shrinks_context_not_hits(self):
        self.write_hits("c.cs", 30, {10, 12})
        # 找到一种输出预算：完整上下文区块放不下，但两个命中行本身都能完整交付
        found = False
        for cap in range(200, 900, 5):
            with patch.object(main, "SEARCH_OUTPUT_CAP", cap):
                result = await self.tool.call(
                    None,
                    source="test",
                    pattern="needle",
                    context_lines=6,
                    max_matches=10,
                )
                if "已缩上下文" in result:
                    found = True
                    self.assertEqual(
                        self.hit_positions(result), [("c.cs", 10), ("c.cs", 12)]
                    )
                    self.assertLessEqual(len(result), cap)
                    break
        self.assertTrue(found, "未找到触发上下文收缩的预算区间")

    async def test_fit_output_uses_locators_without_cutting_lines(self):
        big = "x.cs:1: " + "y" * 2000
        groups = [
            main._PageGroup(1, [big], [big], ["x.cs:1 [仅保留命中位置]"]),
            main._PageGroup(
                1, ["y.cs:2: needle"], ["y.cs:2: needle"], ["y.cs:2 [仅保留命中位置]"]
            ),
        ]
        with patch.object(main, "SEARCH_OUTPUT_CAP", 650):
            result, delivered = main._fit_output(
                "[test] content 模式，命中 2 行", groups, 0, 10, 2
            )
        self.assertGreaterEqual(delivered, 1)
        self.assertLessEqual(len(result), 650)
        for line in result.splitlines():
            self.assertLess(len(line), 300)
        self.assertIn("x.cs:1", result)

    async def test_context_reread_failure_keeps_hits_and_marks_incomplete(self):
        self.write_hits("r.cs", 10, {5})
        real_open = open
        target = os.path.realpath(self.root / "r.cs")
        target_norm = os.path.normcase(target)
        opened = {"count": 0}

        def flaky_open(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)) and (
                os.path.normcase(os.path.realpath(str(file))) == target_norm
            ):
                opened["count"] += 1
                if opened["count"] > 1:
                    raise OSError(5, "I/O error", target)
            return real_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=flaky_open):
            result = await self.tool.call(
                None,
                source="test",
                pattern="needle",
                context_lines=2,
                max_matches=10,
            )
        self.assertGreaterEqual(opened["count"], 2)
        self.assertIn(("r.cs", 5), self.hit_positions(result))
        self.assertIn("不全", result)
        self.assertNotIn(str(self.root), result)
        self.assertNotIn(os.path.realpath(str(self.root)), result)

    async def test_files_frecency_paging_keeps_order_across_pages(self):
        for name in ("f0.cs", "f1.cs", "f2.cs", "f3.cs", "f4.cs", "f5.cs"):
            self.write(name, "needle\n")
        self.plugin.kv_ready = True
        self.plugin.kv = {
            "frecency:test": {"f2.cs": {"s": 10.0, "t": main._now_hours()}}
        }
        self.plugin._kv_tasks = set()

        async def fake_save(*_args):
            return None

        self.plugin._save_kv = fake_save

        pages = []
        for offset in (0, 2, 4):
            text = await self.tool.call(
                None,
                source="test",
                pattern="needle",
                mode="files",
                max_matches=2,
                offset=offset,
            )
            pages.append(text)
        self.assertIn("f2.cs", pages[0])
        self.assertIn("f0.cs", pages[0])
        self.assertLess(pages[0].index("f2.cs"), pages[0].index("f0.cs"))
        self.assertIn("f1.cs", pages[1])
        self.assertIn("f3.cs", pages[1])
        self.assertNotIn("f0.cs", pages[1])
        self.assertNotIn("f2.cs", pages[1])
        self.assertIn("f4.cs", pages[2])
        self.assertIn("f5.cs", pages[2])

        all_listing = "\n".join(pages)
        for name in ("f0.cs", "f1.cs", "f2.cs", "f3.cs", "f4.cs", "f5.cs"):
            self.assertEqual(all_listing.count(name), 1)
        end = await self.tool.call(
            None,
            source="test",
            pattern="needle",
            mode="files",
            max_matches=2,
            offset=6,
        )
        self.assertIn("本页无内容", end)

    async def test_search_numeric_params_reject_bad_types_and_negatives(self):
        self.write_hits("a.cs", 10, {1, 2, 3})
        for key, values in (
            ("max_matches", (0, -1, "5", True)),
            ("offset", (-1, "x", True)),
            ("context_lines", (-1, "x", True)),
        ):
            for value in values:
                with self.subTest(key=key, value=value):
                    result = await self.tool.call(
                        None,
                        source="test",
                        pattern="needle",
                        **{key: value},
                    )
                    self.assertTrue(result.startswith("error:"), result)

        ok = await self.tool.call(
            None,
            source="test",
            pattern="needle",
            context_lines=99,
            max_matches=2,
        )
        self.assertEqual(len(self.hit_positions(ok)), 2)


class ConfigAndLineBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "source"
        self.root.mkdir()
        self.plugin = Plugin(self.root)
        self.plugin.search_index_path = temporary.name
        self.search = main.SelfSearchTool(plugin_ref=self.plugin)
        self.read_tool = main.SelfReadTool(plugin_ref=self.plugin)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    @staticmethod
    def hit_positions(text):
        return [
            (rel, int(ln))
            for rel, ln in re.findall(
                r"(?m)^([^\s:]+):(\d+)(?:: | \[仅保留命中位置\])", text
            )
        ]

    async def test_max_matches_cap_smaller_than_default_and_default_40(self):
        self.write("many.cs", "needle\n" * 300)
        for admin_cap, req_matches, expected_count in (
            (5, None, 5),  # 管理员上限小于默认 40：默认 40 也被压到 5
            (50, None, 40),  # 未指定时保留默认 40
            (150, 180, 150),  # 管理员上限小于请求值和硬上限
            (500, 300, 200),  # 管理员上限大于硬上限 200：仍按 200 封顶
            (500, 20, 20),  # 请求小于管理员上限和硬上限
        ):
            with self.subTest(cap=admin_cap, req=req_matches):
                self.plugin.config["max_matches_cap"] = admin_cap
                kwargs = {} if req_matches is None else {"max_matches": req_matches}
                result = await self.search.call(
                    None, source="test", pattern="needle", **kwargs
                )
                self.assertEqual(len(self.hit_positions(result)), expected_count)

        # FTS5 与降级路径同样按生效值分页
        self.plugin.config["max_matches_cap"] = 5
        fts = await self.search.call(
            None, source="test", pattern="needle", search_mode="fts5"
        )
        self.assertIn("fts5 content 模式", fts)
        self.assertEqual(len(self.hit_positions(fts)), 5)

        # FTS5 因 case_sensitive=true 降级 exact 也按生效上限分页
        degraded = await self.search.call(
            None,
            source="test",
            pattern="needle",
            search_mode="fts5",
            case_sensitive=True,
        )
        self.assertIn("[fts5 降级]", degraded)
        self.assertEqual(len(self.hit_positions(degraded)), 5)
        filtered = await self.search.call(
            None,
            source="test",
            pattern="needle",
            search_mode="fts5",
            file_glob="*.cs",
        )
        self.assertIn("fts5 content 模式", filtered)
        self.assertEqual(len(self.hit_positions(filtered)), 5)

    async def test_batch_shared_budget_per_item_cap_and_unreturned_items(self):
        for i in range(1, 5):
            self.write(
                f"b{i}.cs",
                "".join(f"b{i} line {n}\n" for n in range(1, 101)),
            )
        # 8 个文件共享顶层 max_chars=600，而不是每个文件各拿 600
        files = [{"path": f"b{(i % 4) + 1}.cs"} for i in range(8)]
        result = await self.read_tool.call(
            None, source="test", files=files, max_chars=600
        )
        self.assertIn("批量读取 8 个文件", result)
        self.assertIn("未返回项", result)
        self.assertIn("续读 start_line=", result)
        self.assertIn("Partial", result)
        self.assertLessEqual(len(result), main.SEARCH_OUTPUT_CAP)
        # 第一项在共享预算内完整或部分显示，后续项不会被各自重发 600 字符顶穿共享预算
        total_body_lines = re.findall(r"(?m)^\d+: ", result)
        self.assertLess(len(total_body_lines), 100)

        # 单项 max_chars 小于剩余共享预算时生效；超过剩余共享预算时受剩余预算约束
        one_item_cap = await self.read_tool.call(
            None,
            source="test",
            files=[
                {"path": "b1.cs", "max_chars": 40},
                {"path": "b2.cs"},
            ],
            max_chars=400,
        )
        self.assertIn("1: b1 line 1", one_item_cap)
        self.assertIn("b1.cs", one_item_cap)
        self.assertIn("b2.cs", one_item_cap)

    async def test_batch_1_8_9_and_version_stamp(self):
        self.write("a.cs", "x\n")
        for count, ok in ((1, True), (8, True), (9, False)):
            files = [{"path": "a.cs"} for _ in range(count)]
            result = await self.read_tool.call(None, source="test", files=files)
            self.assertEqual(not result.startswith("error:"), ok)

        plain = await self.read_tool.call(None, source="test", files=[{"path": "a.cs"}])
        self.assertIn("[test] 批量读取 1 个文件", plain)

        self.write("version.json", '{"versionText": "v23350"}')
        stamped = await self.read_tool.call(
            None, source="test", files=[{"path": "a.cs"}]
        )
        self.assertTrue(
            stamped.startswith("[v23350] [test] 批量读取 1 个文件"), stamped
        )
        single_stamped = await self.read_tool.call(None, source="test", path="a.cs")
        self.assertTrue(single_stamped.startswith("[v23350] [test] a.cs"))

    async def test_tiny_budget_batch_keeps_footer_within_global_cap(self):
        long_lines = "".join("行内容" * 100 + f" {i}\n" for i in range(1, 30))
        for i in range(8):
            self.write(f"t{i}.cs", long_lines)
        self.write("version.json", '{"versionText": "v-long-stamp-测试"}')
        with patch.object(main, "SEARCH_OUTPUT_CAP", 700):
            result = await self.read_tool.call(
                None,
                source="test",
                files=[{"path": f"t{i}.cs"} for i in range(8)],
                max_chars=5000,
            )
            self.assertLessEqual(len(result), 700)
            self.assertIn("Partial", result)
            self.assertIn("start_line", result)

    async def test_long_json_hit_after_char_300_keeps_hit_context_and_marks_cut(self):
        prefix = "a" * 350
        suffix = "b" * 200
        line = f'{{"key": "{prefix}", "targetSymbol": "{suffix}"}}'
        self.write("long.json", line + "\n")
        for mode in ("exact", "fts5"):
            with self.subTest(mode=mode):
                result = await self.search.call(
                    None,
                    source="test",
                    pattern="targetSymbol",
                    search_mode=mode,
                )
                self.assertNotIn("[fts5 降级]", result)
                self.assertIn("targetSymbol", result)
                self.assertIn("行内截断", result)
                self.assertIn("…", result)

    async def test_regex_and_correction_preserve_match_before_trailing_whitespace(self):
        self.write("long.txt", "x" * 500 + "targetSymbol   \n")
        for pattern, regex in (
            (r"targetSymbol\s+$", True),
            ("other|targetSymbol", False),
        ):
            with self.subTest(pattern=pattern):
                out = await self.search.call(
                    None, source="test", pattern=pattern, is_regex=regex
                )
                self.assertIn("long.txt:1: …", out)
                self.assertIn("targetSymbol   ", out)
                self.assertIn("行内截断", out)
                if not regex:
                    self.assertIn("候选预览", out)

    async def test_fts_fallback_keeps_paging_and_limits_empty_results(self):
        self.write("long.txt", ("xy" + "x" * 320 + "\n") * 100)
        args = {
            "source": "test",
            "pattern": "xy",
            "search_mode": "fts5",
            "max_matches": 100,
        }
        out = await self.search.call(None, **args)
        self.assertTrue(out.startswith("[fts5 降级]"))
        self.assertLessEqual(len(out), 16000)
        hits = self.hit_positions(out)
        self.assertTrue(hits)
        self.assertIn(f"offset={len(hits)} 继续", out)
        resumed = await self.search.call(None, offset=len(hits), **args)
        self.assertEqual(self.hit_positions(resumed)[0], ("long.txt", len(hits) + 1))

        args["source"] = "s" * 20000
        self.plugin.config["sources"][0]["name"] = args["source"]
        empty = await self.search.call(None, file_glob="missing", **args)
        self.assertTrue(empty.startswith("[fts5 降级]"))
        self.assertLessEqual(len(empty), 16000)

    async def test_read_long_line_and_utf8_mark_inline_truncation(self):
        raw = "中文字符" * 100  # 400 个字符，UTF-8 多字节
        self.write("cn.txt", raw + "\nsecond\n")
        result = await self.read_tool.call(
            None, source="test", path="cn.txt", start_line=1, end_line=2
        )
        self.assertIn("行内截断", result)
        self.assertIn("400", result)
        self.assertIn("2: second", result)
        line1 = next(ln for ln in result.splitlines() if ln.startswith("1: "))
        self.assertTrue(line1.endswith(f"[行内截断：共 {len(raw)} 字符]"))
        self.assertNotIn("续读", result)
        self.assertEqual(len(line1), 3 + 300 + len(f"… [行内截断：共 {len(raw)} 字符]"))

        short = await self.read_tool.call(
            None, source="test", path="cn.txt", start_line=2, end_line=2
        )
        self.assertEqual(short, "[test] cn.txt\n2: second\n")
        self.assertNotIn("行内截断", short)

    async def test_limit_includes_hint_in_hard_cap_and_keeps_whole_lines(self):
        text = "[test] f.cs\n" + "".join(f"{i}: abcdefghij\n" for i in range(1, 40))
        capped = main._limit(text, 200, "输出超限：请缩小 max_chars 并保持原终点。")
        self.assertLessEqual(len(capped), 200)
        self.assertIn("输出超限", capped)
        self.assertIn("保持原终点", capped)
        body_lines = re.findall(r"(?m)^(\d+): abcdefghij$", capped)
        self.assertTrue(body_lines)
        # 完整行未半截：最后一行也带完整 abcdefghij
        last_num = body_lines[-1]
        self.assertIn(f"{last_num}: abcdefghij\n", capped)
        tiny = main._limit(text, 50, "很长的提示" * 20)
        self.assertLessEqual(len(tiny), 50)

    async def test_lsp_location_preview_marks_long_lines(self):
        long_line = "x" * 500
        self.write("loc.cs", long_line + "\n")
        abs_path = os.path.realpath(self.root / "loc.cs")
        root_real = os.path.realpath(str(self.root))
        from astrbot_plugin_self_file_search import main as m

        with patch.object(m, "uri_to_path", return_value=abs_path):
            out = m._format_locations(
                root_real,
                [{"uri": "file:///fake/loc.cs", "range": {"start": {"line": 0}}}],
                10,
                root_real,
            )
        self.assertIn("行内截断", out)
        self.assertIn("500", out)


class ReviewEdgeCaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "source"
        self.root.mkdir()
        self.plugin = Plugin(self.root)
        self.plugin.search_index_path = temporary.name
        self.read_tool = main.SelfReadTool(plugin_ref=self.plugin)
        self.search_tool = main.SelfSearchTool(plugin_ref=self.plugin)

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    async def test_partial_reread_oserror_never_emits_blank_context(self):
        self.write("p.cs", "".join(f"line{i}\n" for i in range(1, 21)))
        target_norm = os.path.normcase(os.path.realpath(self.root / "p.cs"))
        real_open = open
        calls = {"n": 0}

        def mid_fail_open(file, *args, **kwargs):
            if (
                isinstance(file, (str, os.PathLike))
                and os.path.normcase(os.path.realpath(str(file))) == target_norm
            ):
                calls["n"] += 1
                if calls["n"] > 1:
                    import contextlib

                    @contextlib.contextmanager
                    def cm():
                        with real_open(file, encoding="utf-8", errors="replace") as f:

                            def lines():
                                for i, line in enumerate(f, 1):
                                    if i == 12:
                                        raise OSError(5, "I/O error")
                                    yield line

                            yield lines()

                    return cm()
            return real_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=mid_fail_open):
            result = await self.search_tool.call(
                None,
                source="test",
                pattern="^line10$",
                is_regex=True,
                context_lines=3,
            )
        self.assertIn("结果可能不全", result)
        self.assertIn("p.cs:10: line10", result)
        self.assertNotIn("p.cs-9- ", result)

    async def test_revised_file_between_scan_and_reread_not_mixed(self):
        path = self.root / "v.cs"
        self.write("v.cs", "before\nneedle\nafter\n")
        _, version = main._read_lines(str(path))
        args = (
            str(self.root),
            [("v.cs", 2)],
            {"v.cs": {2: "needle"}},
            1,
            {"v.cs": version},
        )
        groups, failed = main._content_groups(*args)
        self.assertFalse(failed)
        self.assertIn("v.cs-1- before", groups[0].lines)

        for hit in ("needle", "different"):
            with self.subTest(hit=hit):
                self.write("v.cs", f"CHANGED\n{hit}\nafter\n")
                groups, failed = main._content_groups(*args)
                self.assertEqual(failed, {"v.cs"})
                self.assertEqual(groups[0].lines, ["v.cs:2: needle"])

    async def test_sparse_context_keeps_only_requested_intervals(self):
        path = str(self.root / "sparse.cs")
        self.write("sparse.cs", "hit\n" + "gap\n" * 99998 + "hit\n")
        version = main._file_version(path)
        context = main._read_context(path, [[1, 3], [99998, 100002]], version)
        self.assertEqual(list(context), [1, 2, 3, 99998, 99999, 100000])
        result = await self.search_tool.call(
            None, source="test", pattern="hit", context_lines=2
        )
        self.assertIn("sparse.cs:1: hit", result)
        self.assertIn("sparse.cs:100000: hit", result)
        self.assertEqual(result.count("- gap"), 4)

    async def test_eof_continuation_preserves_original_end_and_reports_eof(self):
        self.write("Code.cs", "".join(f"line {i}\n" for i in range(1, 101)))
        first = await self.read_tool.call(
            None,
            source="test",
            path="Code.cs",
            start_line=90,
            end_line=500,
            max_chars=45,
        )
        m = re.search(r"start_line=(\d+)&end_line=(\d+)", first)
        self.assertIsNotNone(m, first)
        self.assertEqual(int(m.group(2)), 500)
        second = await self.read_tool.call(
            None,
            source="test",
            path="Code.cs",
            start_line=int(m.group(1)),
            end_line=int(m.group(2)),
            max_chars=4000,
        )
        self.assertIn("100: line 100\n", second)
        self.assertIn("已到文件末尾", second)
        self.assertNotIn("续读", second)

    async def test_all_range_validation_errors_carry_total_lines(self):
        self.write("Code.cs", "".join(f"line {i}\n" for i in range(1, 101)))
        for kwargs in (
            {"start_line": 0},
            {"start_line": "abc"},
            {"start_line": True},
            {"end_line": 0},
            {"end_line": "bad"},
            {"start_line": 50, "end_line": 10},
            {"start_line": 200},
        ):
            with self.subTest(kwargs=kwargs):
                out = await self.read_tool.call(
                    None, source="test", path="Code.cs", **kwargs
                )
                self.assertIn("共 100 行", out)
                self.assertEqual(re.findall(r"(?m)^\s*\d+: ", out), [], out)
        for bad_chars in ("bad", 0, True):
            out = await self.read_tool.call(
                None, source="test", path="Code.cs", max_chars=bad_chars
            )
            self.assertTrue(out.startswith("error:"), out)
            self.assertEqual(re.findall(r"(?m)^\s*\d+: ", out), [], out)

    async def test_malformed_admin_budget_config_falls_back_to_defaults(self):
        self.write("many.cs", "needle\n" * 150)
        for bad_val in ("abc", "", None, True, 0, -5, 1.5, float("inf"), object()):
            with self.subTest(val=bad_val):
                self.plugin.config["max_read_chars"] = bad_val
                out_r = await self.read_tool.call(
                    None, source="test", path="many.cs", max_chars=100
                )
                self.assertIn("1: needle", out_r)
                batch_r = await self.read_tool.call(
                    None, source="test", files=[{"path": "many.cs"}], max_chars=100
                )
                self.assertIn("1: needle", batch_r)

                self.plugin.config["max_matches_cap"] = bad_val
                out_s = await self.search_tool.call(
                    None, source="test", pattern="needle"
                )
                self.assertEqual(len(re.findall(r"(?m)^many\.cs:\d+: ", out_s)), 40)
        self.plugin.config.pop("max_read_chars", None)
        self.plugin.config.pop("max_matches_cap", None)

    async def test_source_errors_are_bounded_and_hide_absolute_paths(self):
        self.plugin.config["sources"][0]["path"] = str(self.root / "missing")
        for tool in (self.search_tool, self.read_tool):
            missing = await tool.call(None, source="test")
            self.assertIn("目录不存在", missing)
            self.assertNotIn(str(self.root), missing)
            unknown = await tool.call(None, source="s" * 20000)
            self.assertTrue(unknown.startswith("error:"))
            self.assertLessEqual(len(unknown), 16000)

    async def test_invalid_version_does_not_interrupt_read_or_search(self):
        self.write("a.cs", "needle\n")
        for version in ([], "v1", None, {"versionText": ["bad"]}, {"version": True}):
            with self.subTest(version=version):
                self.write("version.json", json.dumps(version))
                single = await self.read_tool.call(None, source="test", path="a.cs")
                batch = await self.read_tool.call(
                    None, source="test", files=[{"path": "a.cs"}]
                )
                search = await self.search_tool.call(
                    None, source="test", pattern="needle"
                )
                for out in (single, batch, search):
                    self.assertTrue(out.startswith("[test] "), out)
                    self.assertIn("1: needle", out)
        self.write("version.json", json.dumps({"versionText": {}, "version": 2}))
        out = await self.read_tool.call(None, source="test", path="a.cs")
        self.assertTrue(out.startswith("[2] [test] "), out)

    async def test_huge_version_or_source_name_stays_within_hard_cap(self):
        self.write("a.cs", "needle\n" * 50)
        self.write("version.json", json.dumps({"versionText": "v" * 20000}))
        long_src = "s" * 20000
        self.plugin.config["sources"] = [
            {"name": long_src, "path": str(self.root), "desc": ""}
        ]
        for search_mode in ("exact", "fts5"):
            for mode in ("content", "files", "count"):
                out = await self.search_tool.call(
                    None,
                    source=long_src,
                    pattern="needle",
                    search_mode=search_mode,
                    mode=mode,
                    max_matches=50,
                )
                self.assertNotIn("[fts5 降级]", out)
                self.assertLessEqual(len(out), 16000, (search_mode, mode))
        for read_out in (
            await self.read_tool.call(
                None, source=long_src, path="a.cs", start_line=1, end_line=30
            ),
            await self.read_tool.call(
                None, source=long_src, files=[{"path": "a.cs"}] * 3
            ),
        ):
            self.assertLessEqual(len(read_out), 16000)
        # 无 version.json 普通目录不受影响
        (self.root / "version.json").unlink()
        plain = await self.search_tool.call(
            None, source=long_src, pattern="needle", max_matches=3
        )
        self.assertNotIn("[v" * 10, plain)
        self.assertLessEqual(len(plain), 16000)

    async def test_files_mode_bumps_only_delivered_items_exact_and_fts5(self):
        async def fake_save(*_args):
            return None

        self.plugin.kv_ready = True
        self.plugin.kv = {}
        self.plugin._kv_tasks = set()
        self.plugin._save_kv = fake_save
        for i in range(40):
            self.write(f"f{i:02d}.cs", f"needle {i}\n")
        with patch.object(main, "SEARCH_OUTPUT_CAP", 300):
            out_ex = await self.search_tool.call(
                None,
                source="test",
                pattern="needle",
                mode="files",
                max_matches=40,
            )
        bucket_ex = self.plugin.kv.get("frecency:test") or {}
        bumped_ex = {k for k, v in bucket_ex.items() if v["s"] > 0}
        shown_ex = set(re.findall(r"(?m)^([^\s（]+)\.cs（", out_ex))
        self.assertTrue(shown_ex)
        self.assertLess(len(shown_ex), 40)
        self.assertEqual(bumped_ex, {f"{s}.cs" for s in shown_ex})

        # FTS5 files 模式同样只给真实交付的条目记访问
        self.plugin.kv = {}
        with patch.object(main, "SEARCH_OUTPUT_CAP", 300):
            out_fts = await self.search_tool.call(
                None,
                source="test",
                pattern="needle",
                mode="files",
                search_mode="fts5",
                max_matches=40,
            )
        bucket_fts = self.plugin.kv.get("frecency:test") or {}
        bumped_fts = {k for k, v in bucket_fts.items() if v["s"] > 0}
        shown_fts = {m + ".cs" for m in re.findall(r"(?m)^([^\s（]+)\.cs", out_fts)}
        self.assertIn("fts5 files 模式", out_fts)
        self.assertTrue(shown_fts)
        self.assertLess(len(shown_fts), 40)
        self.assertEqual(bumped_fts, shown_fts)

    async def test_batch_budget_fuzz_never_exceeds_cap_and_keeps_resume(self):
        self.write("version.json", json.dumps({"versionText": "vFuzz-长版本标签"}))
        for i in range(6):
            self.write(
                f"b{i}.cs",
                "".join(
                    ("长" * 150 + f" {n}\n") if n % 3 == 0 else f"b{i} line {n}\n"
                    for n in range(1, 40)
                ),
            )
        files = [
            {"path": "b0.cs"},
            {"path": "missing.cs"},
            {"path": "b1.cs", "max_chars": 20},
            {"path": "b2.cs", "max_chars": 400},
            {"path": "b3.cs", "start_line": 2},
            {"path": "b4.cs", "start_line": 500},
            {"path": "b5.cs"},
            {"path": "b0.cs"},
        ]
        for cap in (250, 350, 500, 800, 1500, 4000):
            for max_chars in (80, 300, 1000, 5000, 20000):
                with self.subTest(cap=cap, max_chars=max_chars):
                    with patch.object(main, "SEARCH_OUTPUT_CAP", cap):
                        out = await self.read_tool.call(
                            None,
                            source="test",
                            files=files,
                            max_chars=max_chars,
                        )
                    self.assertLessEqual(len(out), cap, (cap, max_chars))
                    for line in out.splitlines():
                        if re.match(r"^\d+: ", line):
                            self.assertTrue(
                                line.endswith("行内截断：共 303 字符]")
                                or len(line) < 200,
                                line,
                            )

    async def test_batch_item_cap_failure_does_not_starve_other_items(self):
        self.write("a.cs", "alpha body line 1\n")
        self.write("b.cs", "beta body line 1\n")
        # 第 1 项自身 max_chars 太小（5 字符放不下首行），不影响第 2 项正常返回
        out = await self.read_tool.call(
            None,
            source="test",
            files=[
                {"path": "a.cs", "max_chars": 5},
                {"path": "b.cs"},
            ],
            max_chars=500,
        )
        self.assertIn("预算不足", out)
        self.assertIn("beta body line 1", out)

        # 共享/区块预算放不下时归入未返回项并给出续读 start_line，且总输出不超上限
        big = "x" * 500
        self.write("c.cs", f"{big}\n{big}\n{big}\n")
        for cap in range(400, 2500, 37):
            with patch.object(main, "SEARCH_OUTPUT_CAP", cap):
                res = await self.read_tool.call(
                    None,
                    source="test",
                    files=[{"path": "c.cs"}, {"path": "b.cs"}],
                    max_chars=5000,
                )
            self.assertLessEqual(len(res), cap)


class SymbolToolBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "Quest.cs").write_text("class Quest {}\n", encoding="utf-8")
        plugin = Plugin(self.root)
        plugin._lsp_ext_cache = {}
        self.tool = main.SelfSymbolsTool(plugin_ref=plugin)

    async def test_initialization_and_query_share_one_budget(self):
        client = types.SimpleNamespace(
            workspace_ready=True, symbols=AsyncMock(return_value=[])
        )
        clock = [100]

        async def initialize(*_args, **_kwargs):
            clock[0] = 130
            return client

        with (
            patch.object(
                main, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
            ),
            patch.object(main, "_lsp_client", new=initialize),
        ):
            result = await self.tool.call(None, source="test", query="missing")

        self.assertEqual(client.symbols.await_args.kwargs["timeout"], 60)
        self.assertIn("命中 0 条", result)
        self.assertNotIn("仍在建立索引", result)
        self.assertNotIn("稍后重试", result)

    async def test_timeout_reports_the_actual_phase_instead_of_zero_hits(self):
        async def pending(*_args, **_kwargs):
            await asyncio.get_running_loop().create_future()

        for ready, expected in (
            (None, "初始化尚未完成"),
            (False, "项目加载尚未完成"),
            (True, "符号查询超时"),
        ):
            with self.subTest(ready=ready):
                client = types.SimpleNamespace(
                    workspace_ready=ready, symbols=AsyncMock(side_effect=pending)
                )
                initialize = (
                    AsyncMock(side_effect=pending)
                    if ready is None
                    else AsyncMock(return_value=client)
                )
                with (
                    patch.object(main, "SYMBOL_QUERY_TIMEOUT_SECONDS", 0.02),
                    patch.object(main, "_lsp_client", new=initialize),
                ):
                    result = await self.tool.call(None, source="test", query="Quest")

                self.assertTrue(result.startswith("error:"))
                self.assertIn(expected, result)
                self.assertNotIn("命中 0 条", result)
                initialize.assert_awaited_once()
                if ready is None:
                    client.symbols.assert_not_awaited()
                else:
                    client.symbols.assert_awaited_once()

    async def test_both_timeout_types_preserve_project_loading_phase(self):
        for error_type in (TimeoutError, asyncio.TimeoutError):
            with self.subTest(error_type=error_type):
                client = types.SimpleNamespace(
                    workspace_ready=False,
                    symbols=AsyncMock(side_effect=error_type("loading")),
                )
                with patch.object(
                    main, "_lsp_client", new=AsyncMock(return_value=client)
                ):
                    result = await self.tool.call(None, source="test", query="Quest")

                self.assertIn("项目加载尚未完成", result)
                self.assertNotIn("符号搜索失败", result)
                client.symbols.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
