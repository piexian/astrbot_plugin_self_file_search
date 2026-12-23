"""白名单代码搜索插件：给 LLM 提供受目录白名单约束的搜索与读取工具。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from fnmatch import fnmatch
from typing import Any, NamedTuple

from astrbot.api import AstrBotConfig, logger, star
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from pydantic import Field
from pydantic.dataclasses import dataclass

from .lsp import (
    LSP_TIMEOUT_ERRORS,
    SYMBOL_KINDS,
    LSPManager,
    guess_ext,
    parse_initialization,
    parse_overrides,
    to_utf16_char,
    uri_to_path,
)
from .search_index import (
    FileEntry,
    FtsIndexError,
    FtsUnavailable,
    SearchIndex,
    SyncStats,
)

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".idea", ".vs"}
# frecency：访问一次 +1，按小时半衰（约 24h 衰减到 ~5%）
FRECENCY_HALF_LIFE_HOURS = 24.0
FRECENCY_HOT = 4.0  # >= 该分数标 [常看]
FRECENCY_WARM = 1.5  # >= 该分数标 [看过]
# KV 容量护栏：不设上限会随搜索面无限增长
FRECENCY_MAX_PER_SOURCE = 500  # 每个数据源最多记多少文件
FRECENCY_MAX_SOURCES = 20  # 最多记多少个数据源桶
FRECENCY_DROP_SCORE = 0.05  # 衰减到这个分数以下就删（约 5 天未访问）
FRECENCY_MAX_TOTAL = 5000  # 全局条目硬上限
MAX_SCAN_FILES = 20000
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_SEARCH_HITS = 5000
MAX_LINE_CHARS = 300
SEARCH_TIMEOUT_SECONDS = 20
SEARCH_OUTPUT_CAP = 16000
FTS5_MIN_PATTERN_CHARS = 3  # trigram 索引无法回答更短的字面量
FTS5_MAX_CANDIDATES = 200  # 每次最多处理多少个候选文件
FTS5_CANDIDATE_FETCH = 400  # 先多取一些，供 file_glob/exclude_glob 过滤
PLUGIN_NAME = "astrbot_plugin_self_file_search"  # 与 metadata.yaml 的 name 一致
SYMBOL_QUERY_TIMEOUT_SECONDS = 90


def _astrbot_whitelist_sources() -> dict[str, dict]:
    """把 AstrBot 自身白名单目录映射为数据源（与内置 fs 工具的非管理员可读范围对齐）：
    工作区、全局技能、插件/内置插件的 skills 子目录、临时目录。"""
    out: dict[str, dict] = {}
    try:
        from astrbot.core.utils.astrbot_path import (
            get_astrbot_builtin_plugin_path,
            get_astrbot_plugin_path,
            get_astrbot_skills_path,
            get_astrbot_system_tmp_path,
            get_astrbot_workspaces_path,
        )
    except Exception as exc:  # noqa: BLE001 - AstrBot 路径模块不可用时只影响白名单并入，不影响自建源
        logger.debug(f"astrbot path helpers unavailable: {exc}")
        return out

    def add(name: str, path: str, desc: str) -> None:
        if path and os.path.isdir(path) and name not in out:
            out[name] = {"path": path, "desc": desc}

    add("workspace", get_astrbot_workspaces_path(), "AstrBot 会话工作区根目录")
    add("skills", get_astrbot_skills_path(), "AstrBot 全局技能（只读）")
    try:
        for base, prefix, label in (
            (get_astrbot_plugin_path(), "plugin", "插件"),
            (get_astrbot_builtin_plugin_path(), "builtin", "内置插件"),
        ):
            for entry in sorted(os.listdir(base)):
                sk = os.path.join(base, entry, "skills")
                add(f"{prefix}_{entry}", sk, f"AstrBot {label}技能（只读）")
    except OSError:
        pass
    add("tmp", get_astrbot_system_tmp_path(), "AstrBot 系统临时目录")
    return out


def _sources(config) -> dict[str, dict]:
    """合并数据源：template_list 条目 + AstrBot 白名单目录（include_astrbot 开关）。"""
    out: dict[str, dict] = {}
    for item in config.get("sources") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        path = str(item.get("path", "")).strip()
        if not name or not path or not item.get("enabled", True):
            continue
        out[name] = {"path": path, "desc": str(item.get("desc", "")).strip()}
    if config.get("include_astrbot", True):
        for name, entry in _astrbot_whitelist_sources().items():
            out.setdefault(name, entry)  # 管理员自建的同名条目优先
    return out


def _contain(root: str, rel: str) -> str | None:
    """把相对路径安全解析到白名单根目录以内；越界或非法返回 None。"""
    rel = rel.replace("\\", "/").lstrip("/")
    if os.path.isabs(rel) or ".." in rel.split("/"):
        return None
    cand = os.path.realpath(os.path.join(root, rel))
    root_real = os.path.realpath(root)
    if cand != root_real and not cand.startswith(root_real + os.sep):
        return None
    return cand


def _stamp(root: str) -> str:
    try:
        with open(os.path.join(root, "version.json"), encoding="utf-8") as f:
            data = json.load(f)
        text = str(data.get("versionText") or data.get("version") or "")[:80]
        return f"[{text}] " if text else ""
    except (OSError, ValueError):
        return ""


def _frecency_key(src: str) -> str:
    return f"frecency:{src}"


def _frecency_load(plugin, src: str) -> dict:
    """{rel: [score, last_epoch_hours]}；KV 里是 {rel: {"s": float, "t": float}}。"""
    raw = plugin.kv.get(_frecency_key(src), {}) if plugin and plugin.kv_ready else {}
    return {k: [v.get("s", 0.0), v.get("t", 0.0)] for k, v in (raw or {}).items()}


def _gc_frecency(kv: dict, now: float | None = None) -> dict:
    """容量与过期淘汰：防止 KV 随搜索面无限增长。
    1) 删掉衰减到 FRECENCY_DROP_SCORE 以下的条目；
    2) 每源只留分数最高的 FRECENCY_MAX_PER_SOURCE 条；
    3) 源数超限时删掉最冷（总分最低）的源；
    4) 全局条目硬上限兜底。"""
    now = now if now is not None else _now_hours()
    out: dict = {}
    for key, bucket in kv.items():
        kept = {}
        for rel, v in (bucket or {}).items():
            s_old = v.get("s", 0.0)
            t_old = v.get("t", now)
            score = s_old * (0.5 ** ((now - t_old) / FRECENCY_HALF_LIFE_HOURS))
            if score <= FRECENCY_DROP_SCORE:
                continue  # 太久没访问，直接丢
            kept[rel] = {"s": round(score, 3), "t": round(t_old, 3)}
        if not kept:
            continue
        if len(kept) > FRECENCY_MAX_PER_SOURCE:
            top = sorted(kept.items(), key=lambda kv2: -kv2[1]["s"])[
                :FRECENCY_MAX_PER_SOURCE
            ]
            kept = dict(top)
        out[key] = kept
    # 源数超限：按总分排序，丢最冷的
    if len(out) > FRECENCY_MAX_SOURCES:
        ranked = sorted(
            out.items(), key=lambda kv2: -sum(v["s"] for v in kv2[1].values())
        )
        out = dict(ranked[:FRECENCY_MAX_SOURCES])
    # 全局硬上限：再按分数截断
    total = sum(len(v) for v in out.values())
    if total > FRECENCY_MAX_TOTAL:
        flat = [(k, rel, v["s"]) for k, b in out.items() for rel, v in b.items()]
        flat.sort(key=lambda x: -x[2])
        flat = flat[:FRECENCY_MAX_TOTAL]
        out = {}
        for k, rel, sc in flat:
            out.setdefault(k, {})[rel] = {"s": sc, "t": round(now, 3)}
    return out


def _frecency_bump(plugin, src: str, rels: list) -> None:
    """记一次访问（衰减后的旧分 + 1），随后跑 GC 控制体积。"""
    if not (plugin and plugin.kv_ready) or not rels:
        return
    now = _now_hours()
    data = _frecency_load(plugin, src)
    for rel in rels:
        s_old, t_old = data.get(rel, [0.0, now])
        decayed = s_old * (0.5 ** ((now - t_old) / FRECENCY_HALF_LIFE_HOURS))
        data[rel] = [decayed + 1.0, now]
    plugin.kv[_frecency_key(src)] = {
        k: {"s": round(v[0], 3), "t": round(v[1], 3)} for k, v in data.items()
    }
    plugin.kv = _gc_frecency(plugin.kv, now)


def _frecency_annotate(score: float) -> str:
    if score >= FRECENCY_HOT:
        return "  [常看的文件]"
    if score >= FRECENCY_WARM:
        return "  [看过的文件]"
    return ""


def _now_hours() -> float:
    return time.time() / 3600.0


def _err(msg: str) -> str:
    return f"error: {msg}"


def _strict_int(value: Any, name: str) -> int:
    """只接受非布尔的整数，其余抛 ValueError。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数")
    return value


def _cfg_positive_int(value: Any, default: int) -> int:
    """管理员正整数配置兜底：非整数、布尔或 <=0 时回退默认值，不让配置错误抛异常。"""
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _clip_line(text: str) -> str:
    """按行宽截断并显式标注行内截断及总行宽，不把截断行当完整内容。"""
    if len(text) <= MAX_LINE_CHARS:
        return text
    return text[:MAX_LINE_CHARS] + f"… [行内截断：共 {len(text)} 字符]"


def _clip_match_line(text: str, rx: Any | None) -> str:
    """长命中行优先保留命中附近内容（行首前留 40 字符），超出部分标 [行内截断]。"""
    if len(text) <= MAX_LINE_CHARS:
        return text
    match = rx.search(text) if rx is not None else None
    anchor = match.start() if match else 0
    marker = " [行内截断]"
    avail = max(40, MAX_LINE_CHARS - len(marker) - 2)
    start = max(0, min(anchor - 40, len(text) - avail))
    end = min(len(text), start + avail)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + text[start:end] + suffix + marker


def _line_text(abs_path: str, line1: int) -> str:
    """取文件第 line1 行（1 起）的文本；失败返回空串。"""
    try:
        with open(abs_path, encoding="utf-8", errors="replace") as f:
            for i, text in enumerate(f, 1):
                if i == line1:
                    return text.rstrip("\n")
    except OSError:
        pass
    return ""


def _locate(line_text: str, symbol: str | None) -> tuple[str, int] | None:
    """定位指定符号或行内首个至少 3 字符的词，返回名称和字符偏移。"""
    if not symbol:
        match = re.search(r"\w{3,}", line_text)
        if not match:
            return None
        symbol = match.group(0)
    col = line_text.find(symbol)
    if col < 0:
        return None
    return symbol, col


async def _lsp_client(
    plugin, kwargs, root: str, ext_hint: str | None = None, path: str | None = None
):
    """拿到 LSP 客户端；失败返回错误字符串。"""
    if not plugin.config.get("lsp_enabled", True):
        return _err("lsp_enabled 已关闭。")
    ext = str(kwargs.get("ext", "")).strip().lstrip(".").lower() or ext_hint
    if not ext:
        return _err(
            "无法判断语言（数据源里没有已知扩展名的文件），可用 ext 参数显式指定。"
        )
    try:
        overrides = parse_overrides(plugin.config.get("lsp_servers"))
        initialization = parse_initialization(plugin.config.get("lsp_initialization"))
        return await plugin.lsp.get(
            root, ext, overrides, path=path, initialization=initialization
        )
    except ValueError as exc:
        return _err(f"LSP 初始化配置错误：{exc}")
    except RuntimeError as exc:
        logger.debug(f"LSP unavailable: {exc}")
        return _err(str(exc))
    except (TimeoutError, OSError) as exc:
        logger.warning(f"LSP startup failed: {exc}")
        return _err(f"语言服务器启动失败：{exc}")


def _format_locations(root: str, result, limit: int, root_real: str) -> str:
    """把 Location/LocationLink 列表格式化成 rel:line: text。"""
    if result is None:
        return ""
    if isinstance(result, dict):
        result = [result]
    lines: list[str] = []
    seen: set[str] = set()
    for item in result or []:
        if "targetUri" in item:  # LocationLink
            uri = item["targetUri"]
            rng = item.get("targetSelectionRange") or item.get("targetRange") or {}
        else:
            uri = item.get("uri", "")
            rng = item.get("range", {})
        abs_path = uri_to_path(uri)
        if not abs_path.startswith(root_real + os.sep) and abs_path != root_real:
            continue  # 服务器跑在工作区里，理论上越不了界；双保险
        rel = os.path.relpath(abs_path, root).replace("\\", "/")
        line1 = rng.get("start", {}).get("line", 0) + 1
        key = f"{rel}:{line1}"
        if key in seen:
            continue
        seen.add(key)
        text = _clip_line(_line_text(abs_path, line1))
        lines.append(f"{rel}:{line1}: {text}")
        if len(lines) >= limit:
            break
    return "\n".join(lines)


def _pick_source(kwargs: dict, cfg: dict) -> tuple[str, str] | str:
    """返回 (名称, 根目录) 或错误信息字符串。"""
    sources = _sources(cfg)
    if not sources:
        return _err(
            "未配置数据源，请在插件配置「数据源白名单」里添加条目（名称 + 绝对路径）。"
        )
    src = str(kwargs.get("source", "")).strip()
    if src not in sources:
        listing = "、".join(
            f"{name}（{entry['desc']}）" if entry["desc"] else name
            for name, entry in sources.items()
        )
        return _err(f"未知数据源 {src!r}，可用：{listing}")
    root = sources[src]["path"]
    if not os.path.isdir(root):
        logger.warning(
            f"self file search: data source {src!r} path does not exist: {root}"
        )
        return _err(f"数据源目录不存在：{root}")
    return src, root


def _parse_excludes(raw) -> list[str]:
    """exclude_glob: 逗号/空格分隔，允许前缀 !（与 fff 的排除语法一致）。"""
    if not raw:
        return []
    text = str(raw)
    out = []
    for part in re.split(r"[,\s]+", text):
        p = part.strip().lstrip("!")
        if p:
            out.append(p)
    return out


def _parse_file_globs(raw) -> list[str]:
    """file_glob：逗号分隔，支持文件名或数据源相对路径模式。"""
    patterns = [p.strip().replace("\\", "/") for p in str(raw or "").split(",")]
    return [p for p in patterns if p] or ["*"]


def _matches_file_globs(rel: str, patterns: list[str]) -> bool:
    """纯文件名模式匹配 basename，含目录的模式匹配相对路径。"""
    rel = rel.replace("\\", "/")
    base = rel.rsplit("/", 1)[-1]
    for pattern in patterns:
        target = rel if "/" in pattern else base
        if fnmatch(target, pattern):
            return True
    return False


def _is_excluded(rel: str, exclude: list[str]) -> bool:
    """相对路径或其任一路径段命中排除模式则跳过。"""
    base = rel.rsplit("/", 1)[-1]
    for pat in exclude:
        if fnmatch(rel, pat) or fnmatch(base, pat):
            return True
        # 目录前缀形式（如 generated/）
        if pat.endswith("/") and rel.startswith(pat):
            return True
    return False


def _read_lines(path: str) -> tuple[list[str], bool]:
    """同步读全部行，返回内容和读取是否成功。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.readlines(), True
    except OSError:
        return [], False


def _compile(pattern: str, case_sensitive: bool, is_regex: bool):
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.compile(pattern if is_regex else re.escape(pattern), flags)


CORRECTION_PREVIEW_MATCHES = 24
CORRECTION_PREVIEW_ENTRIES = 6
_REGEX_ESCAPED_META = frozenset(".\\\\+*?()[]{}|^$")
_REGEX_SHORTHAND = frozenset("dDsSwWbBAZzG")
_REGEX_ESCAPES = _REGEX_ESCAPED_META | _REGEX_SHORTHAND


class SearchCorrection(NamedTuple):
    """描述一次疑似正则误用及其安全字面量预检。"""

    kind: str
    error: str | None
    preview_regexes: tuple[Any, ...]


def _is_unescaped(pattern: str, index: int) -> bool:
    slashes = 0
    cursor = index - 1
    while cursor >= 0 and pattern[cursor] == "\\":
        slashes += 1
        cursor -= 1
    return slashes % 2 == 0


def _has_unescaped(pattern: str, target: str) -> bool:
    return any(
        char == target and _is_unescaped(pattern, index)
        for index, char in enumerate(pattern)
    )


def _split_unescaped(pattern: str, target: str) -> tuple[str, ...]:
    parts: list[str] = []
    start = 0
    for index, char in enumerate(pattern):
        if char == target and _is_unescaped(pattern, index):
            parts.append(pattern[start:index].strip())
            start = index + 1
    parts.append(pattern[start:].strip())
    return tuple(parts)


def _has_regex_escape(pattern: str, targets: frozenset[str] = _REGEX_ESCAPES) -> bool:
    index = 0
    while index < len(pattern) - 1:
        if pattern[index] != "\\":
            index += 1
            continue
        start = index
        while index < len(pattern) and pattern[index] == "\\":
            index += 1
        if (
            (index - start) % 2 == 1
            and index < len(pattern)
            and pattern[index] in targets
        ):
            return True
    return False


def _has_unescaped_wildcard(pattern: str) -> bool:
    return any(
        pattern[index : index + 2] in (".*", ".+") and _is_unescaped(pattern, index)
        for index in range(len(pattern) - 1)
    )


def _has_unescaped_char_class(pattern: str) -> bool:
    for index, char in enumerate(pattern):
        if char != "[" or not _is_unescaped(pattern, index):
            continue
        for end in range(index + 1, len(pattern)):
            if pattern[end] == "]" and _is_unescaped(pattern, end):
                return True
    return False


_REGEX_OPERATORS = frozenset(".^$*+?()[]{}|")


def _has_unescaped_regex_operator(pattern: str) -> bool:
    return any(
        char in _REGEX_OPERATORS and _is_unescaped(pattern, index)
        for index, char in enumerate(pattern)
    )


def _literal_candidate(part: str) -> str | None:
    chars: list[str] = []
    index = 0
    while index < len(part):
        char = part[index]
        if char != "\\":
            chars.append(char)
            index += 1
            continue
        if index + 1 >= len(part) or part[index + 1] not in _REGEX_ESCAPED_META:
            return None
        chars.append(part[index + 1])
        index += 2
    return "".join(chars)


def _safe_preview(parts: tuple[str, ...], case_sensitive: bool) -> tuple[Any, ...]:
    seen: set[str] = set()
    regexes: list[Any] = []
    for part in parts:
        literal = _literal_candidate(part)
        if (
            not literal
            or _has_unescaped_wildcard(part)
            or _has_unescaped_char_class(part)
            or literal in seen
        ):
            continue
        seen.add(literal)
        regexes.append(_compile(literal, case_sensitive, False))
    return tuple(regexes)


def _search_correction_plan(
    pattern: str, is_regex: bool, case_sensitive: bool = False
) -> SearchCorrection | None:
    """识别高置信度的正则误用，并只准备安全的字面量预检。"""
    if is_regex:
        return None
    has_pipe = _has_unescaped(pattern, "|")
    parts = (
        _split_unescaped(pattern, "|")
        if has_pipe
        else (pattern,)
        if _has_regex_escape(pattern)
        else ()
    )
    has_regex_shape = (
        has_pipe or _has_regex_escape(pattern) or _has_unescaped_regex_operator(pattern)
    )
    if not has_regex_shape:
        return None
    if has_pipe and any(not part for part in parts):
        return SearchCorrection("ambiguous", "| 两侧存在空候选", ())
    preview_regexes = _safe_preview(parts, case_sensitive)
    try:
        _compile(pattern, case_sensitive, True)
    except re.error as exc:
        return SearchCorrection("invalid", str(exc), preview_regexes)
    return SearchCorrection("regex", None, preview_regexes)


class FtsScan(NamedTuple):
    """工作线程里完成一次 fts5 检索后的结果。"""

    order: list[str]
    matches: dict[str, dict[int, str]]
    total: int
    scanned: int
    read_incomplete: bool
    indexed: int
    raw_candidates: int
    candidates: list[str]
    ranks: dict[str, float]
    notes: tuple[str, ...]
    stats: SyncStats


def _search_index(plugin) -> SearchIndex:
    """惰性创建插件数据目录下的 search.sqlite3；测试可注入 search_index_path。"""
    index = getattr(plugin, "_fts_index", None)
    if index is not None:
        return index
    base = getattr(plugin, "search_index_path", None)
    if not base:
        base = str(star.StarTools.get_data_dir(PLUGIN_NAME))
    index = SearchIndex(os.path.join(str(base), "search.sqlite3"))
    plugin._fts_index = index
    return index


def _collect_index_entries(
    root: str,
    deadline: float,
    excluded_paths: set[str] | None = None,
) -> tuple[list[FileEntry], int, bool]:
    """收集可索引文件；遍历达到文件数或时间上限时返回不完整标记。"""
    root = os.path.realpath(root)
    excluded = set()
    for excluded_path in excluded_paths or ():
        excluded.add(os.path.realpath(excluded_path))
        excluded.add(os.path.realpath(excluded_path + "-wal"))
        excluded.add(os.path.realpath(excluded_path + "-shm"))
    entries: list[FileEntry] = []
    skipped_large = 0
    visited = 0
    incomplete = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if visited >= MAX_SCAN_FILES or time.monotonic() > deadline:
                incomplete = True
                break
            visited += 1
            path = os.path.join(dirpath, fn)
            path_real = os.path.realpath(path)
            if path_real in excluded:
                continue
            if path_real != root and not path_real.startswith(root + os.sep):
                continue
            try:
                info = os.stat(path_real)
            except OSError:
                continue
            if info.st_size > MAX_FILE_BYTES:
                skipped_large += 1
                continue
            rel = os.path.relpath(path, root).replace("\\", "/")
            entries.append(FileEntry(rel, path_real, info.st_size, info.st_mtime_ns))
        if incomplete:
            break
    return entries, skipped_large, incomplete


class _PageGroup(NamedTuple):
    units: int
    lines: list[str]
    singles: list[str]
    locators: list[str]


def _append_paging(head: str, remain: int, limit: int, offset: int, shown: int) -> str:
    """追加剩余条数与预估页数，让模型知道还有多少、要读几页。"""
    if not remain:
        return head
    pages = max(1, -(-remain // max(limit, 1)))
    return head + (
        f"；还剩 {remain} 条未显示，按 max_matches={limit} 估计还需 {pages} 页"
        f"（offset={offset + shown} 起）"
    )


def _fit_output(
    head: str,
    groups: list[_PageGroup],
    offset: int,
    limit: int,
    total_units: int,
) -> tuple[str, int]:
    """按顺序完整交付分页单位（绝不切半行），只按实际完整交付的单位推进 next_offset。"""
    wanted = sum(g.units for g in groups)
    shrink_note = "（部分区块已缩上下文或仅保留命中位置以适配输出上限）"
    num_max = max(total_units, offset + limit, 1)
    normal_suffix = _append_paging("", max(num_max, limit), limit, offset, limit)
    cut_hint_max = (
        f"\n…（输出超限截断：本次完整交付 {num_max} 条，剩 {num_max} 条；"
        f"翻页用 offset={num_max} 继续，或用 file_glob 收窄、context_lines 调小、"
        "max_matches 调小后重搜）"
    )
    zero_hint = (
        "…（输出超限截断：当前输出预算不足以完整交付下一项，"
        "请调小 context_lines 或 max_matches、收窄 file_glob 后重试）"
    )
    reserve = len(shrink_note) + max(
        len(normal_suffix), len(cut_hint_max), len(zero_hint) + 1
    )
    max_head = max(0, SEARCH_OUTPUT_CAP - reserve - 40)
    if len(head) > max_head:
        head = (head[:max_head] + "…") if max_head > 1 else ""
    budget_for_body = max(0, SEARCH_OUTPUT_CAP - len(head) - reserve)

    out: list[str] = []
    used = 0
    delivered = 0
    shrunk = False

    def fits(lines: list[str]) -> bool:
        return used + sum(len(x) + 1 for x in lines) <= budget_for_body

    for g in groups:
        if fits(g.lines):
            out.extend(g.lines)
            used += sum(len(x) + 1 for x in g.lines)
            delivered += g.units
            continue
        shrunk = True
        stopped = False
        for single, locator in zip(g.singles, g.locators):
            if fits([single]):
                out.append(single)
                used += len(single) + 1
                delivered += 1
            elif fits([locator]):
                out.append(locator)
                used += len(locator) + 1
                delivered += 1
            else:
                stopped = True
                break
        if stopped:
            break

    while out and out[-1] == "":
        out.pop()
    head_out = head + (shrink_note if shrunk else "")
    body = "\n".join(out)

    if delivered >= wanted:
        remain = max(0, total_units - offset - delivered)
        head_out = _append_paging(head_out, remain, limit, offset, delivered)
        return head_out + ("\n" + body if body else ""), delivered

    next_offset = offset + delivered
    remain = max(0, total_units - next_offset)
    if delivered == 0:
        tail = "\n" + zero_hint
    else:
        tail = (
            f"\n…（输出超限截断：本次完整交付 {delivered} 条，剩 {remain} 条；"
            f"翻页用 offset={next_offset} 继续，或用 file_glob 收窄、context_lines 调小、"
            "max_matches 调小后重搜）"
        )
    return head_out + ("\n" + body if body else "") + tail, delivered


def _content_groups(
    root: str,
    page_hits: list[tuple[str, int]],
    matches: dict[str, dict[int, str]],
    ctx_lines: int,
) -> tuple[list[_PageGroup], set[str]]:
    """对已经按命中行分页选出的命中合并上下文；返回区块和上下文重读失败的文件。"""

    def single_group(rel: str, line1: int) -> _PageGroup:
        text = f"{rel}:{line1}: {matches[rel][line1]}"
        return _PageGroup(1, [text], [text], [f"{rel}:{line1} [仅保留命中位置]"])

    if ctx_lines <= 0:
        return [single_group(rel, ln) for rel, ln in page_hits], set()

    by_file: dict[str, list[int]] = {}
    for rel, line1 in page_hits:
        by_file.setdefault(rel, []).append(line1)

    groups: list[_PageGroup] = []
    failed_rels: set[str] = set()
    for rel, sel_lines in by_file.items():
        line_map = matches[rel]
        ordered_lines = sorted(sel_lines)
        selected_set = set(ordered_lines)
        abs_path = _contain(root, rel)
        raw_intervals: list[list[int]] = []
        for line1 in ordered_lines:
            if raw_intervals and line1 - raw_intervals[-1][1] <= ctx_lines + 1:
                raw_intervals[-1][1] = max(raw_intervals[-1][1], line1 + ctx_lines)
            else:
                raw_intervals.append([max(1, line1 - ctx_lines), line1 + ctx_lines])

        raw_lines: dict[int, str] = {}
        total_lines = 0
        read_ok = abs_path is not None
        if abs_path is not None:
            lo = min(a for a, _ in raw_intervals)
            hi = max(b for _, b in raw_intervals)
            try:
                with open(abs_path, encoding="utf-8", errors="replace") as f:
                    for i, text in enumerate(f, 1):
                        total_lines = i
                        if lo <= i <= hi:
                            raw_lines[i] = text.rstrip()
            except OSError:
                read_ok = False

        intervals = [
            (a, min(b, total_lines)) for a, b in raw_intervals if a <= total_lines
        ]
        covered = {ln for a, b in intervals for ln in ordered_lines if a <= ln <= b}
        mismatch = False
        for ln in ordered_lines:
            if ln not in raw_lines:
                mismatch = True
                break
            raw_line = raw_lines[ln]
            expected = line_map[ln]
            if "[行内截断]" in expected:
                core = max(expected.split("…"), key=len).rsplit(" [行内截断]", 1)[0]
                if not core or core not in raw_line:
                    mismatch = True
                    break
            elif raw_line != expected:
                mismatch = True
                break
        if read_ok and covered >= set(ordered_lines) and not mismatch:
            for a, b in intervals:
                hit_nos = [ln for ln in ordered_lines if a <= ln <= b]
                if not hit_nos:
                    continue
                lines = [
                    f"{rel}:{i}: {line_map[i]}"
                    if i in selected_set
                    else f"{rel}-{i}- {_clip_line(raw_lines.get(i, ''))}"
                    for i in range(a, b + 1)
                ]
                lines.append("")
                singles = [f"{rel}:{ln}: {line_map[ln]}" for ln in hit_nos]
                locators = [f"{rel}:{ln} [仅保留命中位置]" for ln in hit_nos]
                groups.append(_PageGroup(len(hit_nos), lines, singles, locators))
            continue

        failed_rels.add(rel)
        groups.extend(single_group(rel, ln) for ln in ordered_lines)
    return groups, failed_rels


@dataclass
class SelfSearchTool(FunctionTool[AstrAgentContext]):
    name: str = "self_search"
    description: str = (
        "Search file contents using short identifiers or literal text; regex needs "
        "is_regex=true. Do not use regex alternatives with is_regex=false; follow [搜索纠错]; correction preview uses safe literals only, and complex regex is not executed; change only named fields. Confirm uncertain paths with self_glob. Narrow file_glob "
        "to the relevant project/version; if empty, check the filter and try a "
        "simpler pattern or wider scope. mode=content returns numbered hit lines "
        "(default); files returns paths containing the pattern; count returns "
        "per-file hit counts. Supports context_lines and offset paging. "
        "search_mode=exact (default) scans files with regex/case control; fts5 "
        "uses a persistent SQLite FTS5 trigram index, accepts literal patterns of "
        "3+ characters case-insensitively, ranks files by bm25 relevance, re-reads "
        "only index candidates for content/count, rejects is_regex=true; follow [搜索纠错] before reporting no result, and falls "
        "back to exact with a visible [fts5 降级] note when the index is unavailable."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Exact configured data source name",
                },
                "pattern": {
                    "type": "string",
                    "description": (
                        "Literal substring by default. For unescaped |, .*, character classes, or escaped regex punctuation, "
                        "set is_regex=true; correction preview uses safe literals only; after [搜索纠错], keep pattern and filters unchanged. Use identifiers, not questions."
                    ),
                },
                "mode": {
                    "type": "string",
                    "enum": ["content", "files", "count"],
                    "description": (
                        "content = hit lines (default); files = matching paths only; "
                        "count = per-file hit counts"
                    ),
                },
                "search_mode": {
                    "type": "string",
                    "enum": ["exact", "fts5"],
                    "description": (
                        "Default exact: full scan, regex and case_sensitive apply. "
                        "fts5: SQLite FTS5 trigram index; literal substrings of 3+ "
                        "characters, case-insensitive; files ranked by bm25 relevance "
                        "(frecency breaks ties); content/count re-read only the candidates. "
                        "Follow [搜索纠错] before reporting no result; is_regex=true is an error here; "
                        "shorter patterns or an unavailable index fall back to exact with a visible "
                        "[fts5 降级] note."
                    ),
                },
                "file_glob": {
                    "type": "string",
                    "description": (
                        "Comma-separated globs; default all files. *.cs matches "
                        "basenames at any depth; src/*.cs matches source-relative "
                        "paths. Confirm uncertain paths with self_glob and select "
                        "the relevant project/version when duplicates exist."
                    ),
                },
                "exclude_glob": {
                    "type": "string",
                    "description": (
                        "Optional globs to skip, comma-separated, "
                        "e.g. '*.Designer.cs, generated/*'; leading ! tolerated"
                    ),
                },
                "is_regex": {
                    "type": "boolean",
                    "description": (
                        "Default false: pattern is literal. Set true for regex operators such as |, "
                        ".*, or character classes. After [搜索纠错], apply only named fields "
                        "and keep other search arguments unchanged."
                    ),
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Case-sensitive matching; default false",
                },
                "context_lines": {
                    "type": "integer",
                    "description": "Optional 0-10 context lines before/after selected hits (content mode only); context is merged AFTER paging by hit lines and never consumes offset/max_matches; default 0",
                },
                "max_matches": {
                    "type": "integer",
                    "description": "Max entries per page (content=hit lines, files/count=files); context lines do not count; default 40; effective limit is min(requested or 40, server max_matches_cap default 100, hard cap 200)",
                },
                "offset": {
                    "type": "integer",
                    "description": "Optional non-negative count of entries to skip for paging (content = hit lines, files/count = files); default 0",
                },
            },
            "required": ["source", "pattern"],
        }
    )
    plugin_ref: Any = None

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        cfg = self.plugin_ref.config if self.plugin_ref else {}
        picked = _pick_source(kwargs, cfg)
        if isinstance(picked, str):
            return picked
        src, root = picked

        pattern = str(kwargs.get("pattern", "")).strip()
        if not pattern:
            return _err("pattern 为空。")
        mode = str(kwargs.get("mode", "content") or "content")
        if mode not in ("content", "files", "count"):
            return _err(f"mode 只支持 content/files/count，收到 {mode!r}")
        search_mode = str(kwargs.get("search_mode", "exact") or "exact")
        if search_mode not in ("exact", "fts5"):
            return _err(f"search_mode 只支持 exact/fts5，收到 {search_mode!r}")
        try:
            rx = _compile(
                pattern,
                bool(kwargs.get("case_sensitive", False)),
                bool(kwargs.get("is_regex", False)),
            )
        except re.error as exc:
            return _err(f"正则无效：{exc}")
        try:
            raw_limit = kwargs.get("max_matches")
            requested_limit = (
                40 if raw_limit is None else _strict_int(raw_limit, "max_matches")
            )
            if requested_limit < 1:
                raise ValueError("max_matches 必须是正整数")
            admin_cap = _cfg_positive_int(cfg.get("max_matches_cap", 100), 100)
            limit = min(requested_limit, admin_cap, 200)
            cap_note = (
                f"（max_matches={requested_limit} 按生效上限 {limit} 条/页）"
                if requested_limit > limit
                else ""
            )
            raw_offset = kwargs.get("offset")
            offset = 0 if raw_offset is None else _strict_int(raw_offset, "offset")
            if offset < 0:
                raise ValueError("offset 必须是非负整数")
            raw_ctx = kwargs.get("context_lines")
            ctx_req = 0 if raw_ctx is None else _strict_int(raw_ctx, "context_lines")
            if ctx_req < 0:
                raise ValueError("context_lines 必须是非负整数")
            ctx_lines = min(ctx_req, 10) if mode == "content" else 0
        except ValueError as exc:
            return _err(str(exc))
        globs = _parse_file_globs(kwargs.get("file_glob"))
        exclude = _parse_excludes(kwargs.get("exclude_glob"))

        exact = {
            "src": src,
            "root": root,
            "mode": mode,
            "pattern": pattern,
            "rx": rx,
            "case_sensitive": bool(kwargs.get("case_sensitive", False)),
            "is_regex": bool(kwargs.get("is_regex", False)),
            "search_mode": search_mode,
            "limit": limit,
            "cap_note": cap_note,
            "offset": offset,
            "ctx_lines": ctx_lines,
            "globs": globs,
            "exclude": exclude,
        }
        if search_mode == "exact":
            return _limit(
                await self._search_exact(**exact),
                SEARCH_OUTPUT_CAP,
                "输出超限：请缩小检索范围或减小 max_matches 后重试。",
            )
        if bool(kwargs.get("is_regex", False)):
            return _err(
                "fts5 只支持字面量子串（trigram 索引），不支持 is_regex=true；"
                "请改用 search_mode=exact。"
            )
        reason = self._fts5_degrade_reason(pattern, kwargs)
        if reason is None:
            try:
                return _limit(
                    await self._search_fts5(**exact),
                    SEARCH_OUTPUT_CAP,
                    "输出超限：请缩小检索范围或减小 max_matches 后重试。",
                )
            except (FtsUnavailable, FtsIndexError) as exc:
                reason = f"FTS5 索引不可用：{exc}"
        # 降级也要可见：先说明原因，再给出 exact 的完整结果
        return await self._search_exact(
            **exact,
            extra_head=f"[fts5 降级] {str(reason)[:200]}；已改用 exact 扫描。\n",
        )

    async def _search_exact(
        self,
        *,
        src: str,
        root: str,
        mode: str,
        pattern: str,
        rx,
        is_regex: bool,
        case_sensitive: bool,
        search_mode: str,
        limit: int,
        cap_note: str,
        offset: int,
        ctx_lines: int,
        globs: list[str],
        exclude: list[str],
        extra_head: str = "",
    ) -> str:
        # 收集每个文件的命中行号（含行文本），扫描由文件数/时限双封顶
        matches: dict[str, dict[int, str]] = {}
        order: list[str] = []
        total = 0
        scanned = 0
        candidate_files = 0
        deadline = time.monotonic() + SEARCH_TIMEOUT_SECONDS
        incomplete = False
        correction_plan = _search_correction_plan(pattern, is_regex, case_sensitive)
        correction_matches: dict[str, dict[int, str]] = {}
        correction_order: list[str] = []
        correction_total = 0
        correction_file_total = 0
        correction_files_seen: set[str] = set()
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                if candidate_files >= MAX_SCAN_FILES or time.monotonic() > deadline:
                    incomplete = True
                    break
                rel = os.path.relpath(os.path.join(dirpath, fn), root).replace(
                    "\\", "/"
                )
                if not _matches_file_globs(rel, globs):
                    continue
                if exclude and _is_excluded(rel, exclude):
                    continue
                candidate_files += 1
                path = _contain(root, rel)
                if path is None:
                    incomplete = True
                    continue
                try:
                    if os.path.getsize(path) > MAX_FILE_BYTES:
                        incomplete = True
                        continue
                    scanned += 1
                    lines, read_ok = await asyncio.to_thread(_read_lines, path)
                    if not read_ok:
                        incomplete = True
                        continue
                    for i, line in enumerate(lines, 1):
                        if rx.search(line):
                            if rel not in matches:
                                matches[rel] = {}
                                order.append(rel)
                            matches[rel][i] = _clip_match_line(line.rstrip(), rx)
                            total += 1
                            if total >= MAX_SEARCH_HITS:
                                incomplete = True
                                break
                            continue
                        if not (correction_plan and correction_plan.preview_regexes):
                            continue
                        correction_match = any(
                            preview.search(line)
                            for preview in correction_plan.preview_regexes
                        )
                        if not correction_match:
                            continue
                        correction_total += 1
                        if rel not in correction_files_seen:
                            correction_files_seen.add(rel)
                            correction_file_total += 1
                        if correction_total > CORRECTION_PREVIEW_MATCHES:
                            continue
                        if rel not in correction_matches:
                            correction_matches[rel] = {}
                            correction_order.append(rel)
                        correction_matches[rel][i] = _clip_match_line(
                            line.rstrip(), None
                        )
                except OSError:
                    incomplete = True
                    continue
                if total >= MAX_SEARCH_HITS:
                    break
            if incomplete:
                break
        logger.debug(
            f"self_search: {src} mode={mode} pattern={pattern!r} "
            f"total={total} scanned={scanned} incomplete={incomplete}"
        )
        head = f"{extra_head}{_stamp(root)}[{src}] {mode} 模式"
        sorted_rels = sorted(order)
        if mode == "files":
            # files 按 frecency 排序（同分保持路径字典序）；只在首页记访问，避免翻页间重排。
            ranked = self._rank_by_frecency(src, sorted_rels)
            page_rels = ranked[offset : offset + limit]
            entries = [
                f"{rel}（{len(matches[rel])} 处）{self._frecency_tag(src, rel)}"
                for rel in page_rels
            ]
            head += f"，命中文件 {len(ranked)} 个"
            if self.plugin_ref and self.plugin_ref.kv_ready:
                head += "（按访问频率排序）"
            total_units = len(ranked)
        elif mode == "count":
            entries = [
                f"{rel}: {len(matches[rel])}"
                for rel in sorted_rels[offset : offset + limit]
            ]
            head += f"，命中文件 {len(sorted_rels)} 个，共 {total} 处"
            total_units = len(sorted_rels)
        else:
            entries = []
            total_units = total
            head += f"，命中 {total} 行"
        if cap_note:
            head += cap_note
        if incomplete:
            head += "（达到上限或扫描超时，结果可能不全，可缩小 pattern 或加 file_glob 再搜）"
        if mode != "content":
            has_page_items = bool(entries)
            has_source = bool(order)
        else:
            hits = [
                (rel, line1) for rel in sorted_rels for line1 in sorted(matches[rel])
            ]
            page_hits = hits[offset : offset + limit]
            has_page_items = bool(page_hits)
            has_source = bool(hits)
        if not has_page_items:
            if has_source:
                return f"{head}，本页无内容，请检查 offset。"
            if candidate_files == 0:
                if incomplete:
                    return f"{head}，扫描不完整，尚不能确定是否有候选文件或内容命中。"
                return f"{head}，文件过滤后没有候选文件，请检查 file_glob/exclude_glob；可用 self_glob 确认路径。"
            if incomplete:
                return f"{head}，已扫描 {scanned}/{candidate_files} 个候选文件，当前无命中；扫描不完整，不能据此认定内容不存在。"
            feedback = self._correction_feedback(
                root=root,
                mode=mode,
                search_mode=search_mode,
                plan=correction_plan,
                order=correction_order,
                matches=correction_matches,
                total=correction_total,
                file_total=correction_file_total,
            )
            return f"{head}，已扫描 {scanned}/{candidate_files} 个候选文件，文件内无命中。{feedback}"
        if mode == "content":
            groups, failed_rels = _content_groups(root, page_hits, matches, ctx_lines)
            if failed_rels:
                head += "（部分文件上下文重读失败或内容已变更，已仅保留命中行，结果可能不全）"
        else:
            groups = [_PageGroup(1, [e], [e], [e]) for e in entries]
        text, delivered = _fit_output(head, groups, offset, limit, total_units)
        if mode == "files" and offset == 0:
            self._bump(src, page_rels[:delivered])
        return text

    def _correction_feedback(
        self,
        *,
        root: str,
        mode: str,
        search_mode: str,
        plan: SearchCorrection | None,
        order: list[str],
        matches: dict[str, dict[int, str]],
        total: int,
        file_total: int,
    ) -> str:
        """为高置信度的疑似正则误用生成可执行的纠错反馈。"""
        if plan is None:
            return ""

        preview: list[str] = []
        summary = ""
        if order:
            if mode == "files":
                preview = [
                    f"{rel}（{len(matches[rel])} 处）"
                    for rel in order[:CORRECTION_PREVIEW_ENTRIES]
                ]
                summary = f"{file_total} 个文件"
            elif mode == "count":
                preview = [
                    f"{rel}: {len(matches[rel])}"
                    for rel in order[:CORRECTION_PREVIEW_ENTRIES]
                ]
                summary = f"{total} 行"
            else:
                preview = [
                    f"{rel}:{line1}: {matches[rel][line1]}"
                    for rel in order
                    for line1 in sorted(matches[rel])
                ][:CORRECTION_PREVIEW_ENTRIES]
                summary = f"{total} 行"

        preview_text = ""
        if order:
            preview_text = "\n[候选预览，仅供确认，不是原始字面量命中]\n" + "\n".join(
                preview
            )
            if total >= CORRECTION_PREVIEW_MATCHES:
                preview_text += "\n（候选预览已封顶，请按下一步重新搜索完整结果。）"

        if plan.kind == "ambiguous":
            return (
                "\n[搜索纠错] 原查询按字面量匹配且未命中；pattern 含空的正则候选，"
                "无法安全预检。请拆分候选分别搜索，不要直接设置 is_regex=true。"
            )
        if plan.kind == "invalid":
            if order:
                return (
                    "\n[搜索纠错] 原查询按字面量匹配且未命中；疑似正则预检失败："
                    f"{plan.error}。相同范围的候选拆分预检发现 {summary}（仅执行安全字面量匹配）。"
                    "\n[下一步] 不要直接设置 is_regex=true；按候选拆分为多个独立 pattern 后分别重试。"
                    + preview_text
                )
            return (
                "\n[搜索纠错] 原查询按字面量匹配且未命中；疑似正则预检失败："
                f"{plan.error}。不要直接设置 is_regex=true，请修正正则或拆分候选分别搜索。"
            )

        retry = (
            "仅将 is_regex=true，并将 search_mode=exact 后重试。"
            if search_mode == "fts5"
            else "仅将 is_regex=true 后重试。"
        )
        if not plan.preview_regexes:
            return (
                "\n[搜索纠错] 原查询按字面量匹配且未命中；检测到疑似正则结构，"
                "复杂正则未执行安全候选预检，当前没有候选预览。"
                f"\n[下一步] {retry}"
            )
        if order:
            return (
                "\n[搜索纠错] 原查询按字面量匹配且未命中；检测到疑似正则结构，"
                f"相同范围的正则预检发现 {summary}（仅执行安全字面量匹配）。"
                f"\n[下一步] {retry}" + preview_text
            )
        return (
            "\n[搜索纠错] 原查询按字面量匹配且未命中；检测到疑似正则结构，"
            f"相同范围的正则预检也未发现候选（仅执行安全字面量匹配）。"
            f"\n[下一步] 如果你的意图是多个候选，{retry}"
            "当前数据没有提供可确认的候选结果。"
        )

    async def _search_fts5(
        self,
        *,
        src: str,
        root: str,
        mode: str,
        pattern: str,
        rx,
        is_regex: bool,
        case_sensitive: bool,
        search_mode: str,
        limit: int,
        cap_note: str,
        offset: int,
        ctx_lines: int,
        globs: list[str],
        exclude: list[str],
    ) -> str:
        index = _search_index(self.plugin_ref)
        active_sources = (
            set(_sources(self.plugin_ref.config)) if self.plugin_ref else {src}
        )
        scan = await asyncio.to_thread(
            self._fts_scan,
            index,
            src,
            root,
            pattern,
            rx,
            mode,
            globs,
            exclude,
            active_sources,
        )
        logger.debug(
            f"self_search fts5: {src} mode={mode} pattern={pattern!r} "
            f"indexed={scan.indexed} candidates={len(scan.candidates)} "
            f"hits={scan.total} notes={len(scan.notes)}"
        )
        head = f"{_stamp(root)}[{src}] fts5 {mode} 模式"
        if mode == "files":
            order = self._rank_fts(src, scan.candidates, scan.ranks)
            page = order[offset : offset + limit]
            entries = [f"{rel}{self._frecency_tag(src, rel)}" for rel in page]
            head += f"，索引命中文件 {len(order)} 个（按 bm25 相关性排序）"
            total_units = len(order)
            has_source = bool(scan.candidates)
        elif mode == "count":
            page = scan.order[offset : offset + limit]
            entries = [f"{rel}: {len(scan.matches[rel])}" for rel in page]
            head += f"，命中文件 {len(scan.order)} 个，共 {scan.total} 处"
            total_units = len(scan.order)
            has_source = bool(scan.order)
        else:
            entries = []
            page_hits = [
                (rel, line1)
                for rel in scan.order
                for line1 in sorted(scan.matches[rel])
            ][offset : offset + limit]
            head += f"，命中 {scan.total} 行"
            total_units = scan.total
            has_source = bool(scan.order)
        if cap_note:
            head += cap_note
        if mode != "files" and len(scan.candidates) > 1:
            head += "（候选按 bm25 相关性排序）"
        if scan.notes:
            head += "（" + "；".join(scan.notes) + "）"
        if mode != "content":
            has_page_items = bool(entries)
        else:
            has_page_items = bool(page_hits)
        if not has_page_items:
            if has_source:
                return f"{head}，本页无内容，请检查 offset。"
            if scan.candidates:
                if scan.read_incomplete:
                    return (
                        f"{head}，已重读 {scan.scanned}/{len(scan.candidates)} 个候选文件，"
                        "重读未完成，尚不能据此认定内容不存在。"
                    )
                return (
                    f"{head}，候选文件重新读取后没有命中行（索引可能过期），"
                    "可重试或用 search_mode=exact 复核。"
                )
            if scan.raw_candidates:
                return (
                    f"{head}，fts5 候选都被 file_glob/exclude_glob 排除，"
                    "请检查过滤条件。"
                )
            if scan.indexed == 0:
                return (
                    f"{head}，数据源内没有可索引文件（空目录、遍历未完成或全部超过 8 MB），"
                    "请用 self_glob 确认路径。"
                )
            if scan.notes:
                return (
                    f"{head}，fts5 索引已同步 {scan.stats.total} 个文件，"
                    "但本次更新或候选扫描不完整，尚不能据此认定内容不存在。"
                )
            return (
                f"{head}，fts5 索引已同步 {scan.stats.total} 个文件，未命中候选；"
                "可换 3 字符以上的字面量，或用 search_mode=exact 复核。"
            )
        if mode == "content":
            groups, failed_rels = _content_groups(
                root, page_hits, scan.matches, ctx_lines
            )
            if failed_rels:
                head += "（部分文件上下文重读失败或内容已变更，已仅保留命中行，结果可能不全）"
        else:
            groups = [_PageGroup(1, [e], [e], [e]) for e in entries]
        text, delivered = _fit_output(head, groups, offset, limit, total_units)
        if mode == "files" and offset == 0:
            self._bump(src, page[:delivered])
        return text

    def _fts_scan(
        self,
        index: SearchIndex,
        src: str,
        root: str,
        pattern: str,
        rx,
        mode: str,
        globs: list[str],
        exclude: list[str],
        active_sources: set[str],
    ) -> FtsScan:
        """在工作线程里完成：遍历→增量索引→bm25 候选→按需重读候选。"""
        root = os.path.realpath(root)
        index.prune_sources(active_sources)
        deadline = time.monotonic() + SEARCH_TIMEOUT_SECONDS
        entries, skipped_large, walk_incomplete = _collect_index_entries(
            root, deadline, {index.db_path}
        )
        stats = index.sync(
            src,
            root,
            entries,
            complete=not walk_incomplete,
            deadline=deadline,
        )
        rows = index.search(src, pattern, FTS5_CANDIDATE_FETCH)
        notes: list[str] = []
        if walk_incomplete:
            notes.append(
                f"目录遍历达到 {MAX_SCAN_FILES} 个文件或 {SEARCH_TIMEOUT_SECONDS} 秒上限"
            )
        if stats.truncated:
            notes.append(
                f"索引更新达到 {SEARCH_TIMEOUT_SECONDS} 秒预算，部分变化文件留待下次"
            )
        if stats.unstable:
            notes.append(f"{len(stats.unstable)} 个文件读取时仍在变化，未写入索引")
        if skipped_large:
            notes.append(f"已跳过 {skipped_large} 个超过 {MAX_FILE_BYTES} 字节的文件")
        filtered = [
            (rel, rank)
            for rel, rank in rows
            if _matches_file_globs(rel, globs)
            and not (exclude and _is_excluded(rel, exclude))
        ]
        truncated = (
            len(rows) >= FTS5_CANDIDATE_FETCH or len(filtered) > FTS5_MAX_CANDIDATES
        )
        filtered = filtered[:FTS5_MAX_CANDIDATES]
        if truncated:
            notes.append(f"候选达到上限 {FTS5_MAX_CANDIDATES} 个，结果可能不全")
        candidates = [rel for rel, _ in filtered]
        ranks = dict(filtered)
        matches: dict[str, dict[int, str]] = {}
        order: list[str] = []
        total = 0
        scanned = 0
        read_incomplete = False
        if mode in ("content", "count") and candidates:
            hit_cap = False
            for rel in candidates:
                if hit_cap or time.monotonic() > deadline:
                    read_incomplete = True
                    notes.append(
                        f"候选重读达到 {SEARCH_TIMEOUT_SECONDS} 秒或 {MAX_SEARCH_HITS} 行上限，"
                        "结果可能不全"
                    )
                    break
                abs_path = _contain(root, rel)
                if abs_path is None:
                    read_incomplete = True
                    if "候选路径越出数据源根目录，已跳过" not in notes:
                        notes.append("候选路径越出数据源根目录，已跳过")
                    continue
                lines, read_ok = _read_lines(abs_path)
                scanned += 1
                if not read_ok:
                    read_incomplete = True
                    if "候选文件读取失败，结果可能不全" not in notes:
                        notes.append("候选文件读取失败，结果可能不全")
                    continue
                hit_lines: dict[int, str] = {}
                for i, line in enumerate(lines, 1):
                    if not rx.search(line):
                        continue
                    hit_lines[i] = _clip_match_line(line.rstrip(), rx)
                    total += 1
                    if total >= MAX_SEARCH_HITS:
                        hit_cap = True
                        break
                if hit_lines:
                    matches[rel] = hit_lines
                    order.append(rel)
        return FtsScan(
            order=order,
            matches=matches,
            total=total,
            scanned=scanned,
            read_incomplete=read_incomplete,
            indexed=len(entries),
            raw_candidates=len(rows),
            candidates=candidates,
            ranks=ranks,
            notes=tuple(notes),
            stats=stats,
        )

    def _rank_fts(
        self, src: str, order: list[str], ranks: dict[str, float]
    ) -> list[str]:
        """bm25 升序（越负越相关），同分按 frecency 降序。"""
        now = _now_hours()
        return sorted(
            order,
            key=lambda rel: (ranks.get(rel, 0.0), -self._score(src, rel, now), rel),
        )

    def _fts5_degrade_reason(self, pattern: str, kwargs: dict) -> str | None:
        """fts5 无法表达该查询时返回降级原因，否则返回 None。"""
        requires_exact = (
            _has_unescaped(pattern, "|")
            or _has_regex_escape(pattern)
            or _has_unescaped_wildcard(pattern)
            or _has_unescaped_char_class(pattern)
        )
        if requires_exact and _search_correction_plan(
            pattern,
            bool(kwargs.get("is_regex", False)),
            bool(kwargs.get("case_sensitive", False)),
        ):
            return "pattern 含疑似正则结构，fts5 只支持字面量"
        if bool(kwargs.get("case_sensitive", False)):
            return "fts5 索引不区分大小写，无法满足 case_sensitive=true"
        if len(pattern) < FTS5_MIN_PATTERN_CHARS:
            return f"pattern 少于 {FTS5_MIN_PATTERN_CHARS} 字符，trigram 索引无法匹配"
        try:
            _search_index(self.plugin_ref)
        except (AttributeError, RuntimeError, ValueError, OSError) as exc:
            return f"无法创建索引：{exc}"
        return None

    def _score(self, src: str, rel: str, now: float | None = None) -> float:
        plugin = self.plugin_ref
        if not (plugin and plugin.kv_ready):
            return 0.0
        now_h = _now_hours() if now is None else now
        data = _frecency_load(plugin, src)
        s_old, t_old = data.get(rel, [0.0, now_h])
        return s_old * (0.5 ** ((now_h - t_old) / FRECENCY_HALF_LIFE_HOURS))

    def _rank_by_frecency(self, src: str, order: list[str]) -> list[str]:
        """稳定排序：frecency 降序，同分保持传入顺序。"""
        if not (self.plugin_ref and self.plugin_ref.kv_ready):
            return list(order)
        now = _now_hours()
        return sorted(order, key=lambda r: -self._score(src, r, now))

    def _frecency_tag(self, src: str, rel: str) -> str:
        return _frecency_annotate(self._score(src, rel))

    def _bump(self, src: str, rels: list[str]) -> None:
        plugin = self.plugin_ref
        if not (plugin and plugin.kv_ready) or not rels:
            return
        _frecency_bump(plugin, src, rels)  # 内部会跑 GC 控制体积
        task = asyncio.create_task(
            plugin._save_kv(src, plugin.kv.get(_frecency_key(src), {}))
        )
        plugin._kv_tasks.add(task)
        task.add_done_callback(plugin._kv_tasks.discard)


class _ReadItem(NamedTuple):
    rel: str
    head: str
    body: str
    more: bool
    error: bool = False
    body_chars: int = 0


@dataclass
class SelfReadTool(FunctionTool[AstrAgentContext]):
    name: str = "self_read"
    description: str = (
        "Read existing source-relative files with numbered lines and an output "
        "budget. Get paths and line numbers from self_glob/search/symbols. Set "
        "start_line/end_line to the needed snippet; bounds are inclusive and a "
        "negative end_line counts from the end (-1 = last line). Explicit start_line "
        "must be a positive integer and end_line cannot be 0 or below start_line; "
        "out-of-range starts and invalid ranges return an error with total line count "
        "instead of substitute lines. Give either path or non-empty files (up to 8 "
        "items), never both. Completed explicit ranges return only the path and "
        "content; only budget truncation or an end beyond EOF adds a range note. "
        "In files batch, top-level max_chars is the shared body budget across items "
        "(default 8000) and item max_chars caps one item; overall output is capped by "
        "max_read_chars and the 16000-char hard cap. A [version] prefix appears when "
        "version.json exists. Lines longer than 300 chars end with [行内截断]."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Exact configured data source name",
                },
                "path": {
                    "type": "string",
                    "description": "Existing source-relative file path from self_glob or search; not a glob; mutually exclusive with files",
                },
                "files": {
                    "type": "array",
                    "description": "Batch-read 1 to 8 files; non-empty array, mutually exclusive with path",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Existing source-relative file path from self_glob or search; not a glob",
                            },
                            "start_line": {
                                "type": "integer",
                                "description": "Optional 1-based positive integer start line; default 1",
                            },
                            "end_line": {
                                "type": "integer",
                                "description": (
                                    "Inclusive end of the needed snippet; negative "
                                    "counts from the end (-1 = last line); must not be "
                                    "0 or resolve below 1 or below start_line. Completed "
                                    "ranges have no continuation hint."
                                ),
                            },
                            "max_chars": {
                                "type": "integer",
                                "description": "Positive integer max characters for this file's body",
                            },
                        },
                        "required": ["path"],
                    },
                },
                "start_line": {
                    "type": "integer",
                    "description": "Optional 1-based positive integer start line; default 1",
                },
                "end_line": {
                    "type": "integer",
                    "description": (
                        "Inclusive end of the needed snippet; negative counts from "
                        "the end (-1 = last line); must not be 0 or resolve below 1 "
                        "or below start_line. Set this to avoid reading the rest of "
                        "the file; only budget truncation or an end beyond EOF adds "
                        "a note."
                    ),
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Optional positive integer max body chars (default 8000); in files batch this is a shared body budget across items; overall output also obeys max_read_chars and the 16000-char hard cap",
                },
            },
            "required": ["source"],
        }
    )
    plugin_ref: Any = None

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        cfg = self.plugin_ref.config if self.plugin_ref else {}
        picked = _pick_source(kwargs, cfg)
        if isinstance(picked, str):
            return picked
        src, root = picked

        files = kwargs.get("files")
        has_path = str(kwargs.get("path", "") or "").strip() != ""
        if files is not None and has_path:
            return _err("path 与 files 互斥，请只传一种。")
        if files is not None:
            if not isinstance(files, list) or not all(
                isinstance(x, dict) for x in files
            ):
                return _err("files 必须是对象数组，每项至少含 path。")
            if not files:
                return _err("files 不能为空数组，请至少提供 1 个文件或改用 path。")
            if len(files) > 8:
                return _err("files 一次最多 8 个文件，分多次调用。")
            try:
                top_chars = (
                    _strict_int(kwargs["max_chars"], "max_chars")
                    if kwargs.get("max_chars") is not None
                    else 8000
                )
            except ValueError as exc:
                return _err(str(exc))
            cfg_chars = _cfg_positive_int(cfg.get("max_read_chars", 32000), 32000)
            budget_cap = min(top_chars, cfg_chars)
            if budget_cap <= 0:
                return _err("max_chars 必须是正整数。")
            remaining_shared = budget_cap
            prefix = f"{_stamp(root)}[{src}] 批量读取 {len(files)} 个文件"
            total_items = len(files)
            blocks: list[str] = []
            truncated = False
            failed: list[str] = []
            unreturned: list[str] = []

            def rest_unreturned(from_idx: int) -> list[str]:
                pending = []
                for j in range(from_idx, total_items + 1):
                    ent = files[j - 1]
                    raw_s = ent.get("start_line")
                    s_val = (
                        raw_s
                        if isinstance(raw_s, int)
                        and not isinstance(raw_s, bool)
                        and raw_s >= 1
                        else 1
                    )
                    rel_j = str(ent.get("path", "") or "").strip() or "(缺少 path)"
                    pending.append(f"#{j} {rel_j}（续读 start_line={s_val}）")
                return pending

            def footer_text(
                unret: list[str],
                extra_failed: list[str],
                force_partial: bool = False,
            ) -> str:
                all_failed = failed + extra_failed
                parts: list[str] = []
                if all_failed:
                    parts.append(
                        "部分项未返回："
                        + "、".join(all_failed)
                        + "；其余成功项不受影响"
                    )
                if unret:
                    parts.append(
                        "未返回项（共享预算或输出上限不足）：" + "、".join(unret)
                    )
                if truncated or force_partial or unret or all_failed:
                    parts.append(
                        "Partial：有文件未显示完整，按各文件提示的 start_line 续读"
                    )
                return "\n（" + "；".join(parts) + "）" if parts else ""

            for idx, entry in enumerate(files, 1):
                rest_un = rest_unreturned(idx + 1)
                cur_un = rest_unreturned(idx)
                worst_footer = max(
                    len(footer_text(rest_un, [cur_un[0]], True)),
                    len(footer_text(cur_un, [], True)),
                )
                used_blocks = sum(len(b) + 1 for b in blocks)
                item_budget = (
                    SEARCH_OUTPUT_CAP - len(prefix) - used_blocks - worst_footer - 32
                )
                if remaining_shared <= 0 or item_budget <= 0:
                    unreturned.extend(cur_un)
                    break

                eff_cap = min(remaining_shared, item_budget)
                item = self._read_entry(root, entry, eff_cap)
                if item.error and "max_chars 预算不足" in item.head:
                    raw_item_max = entry.get("max_chars")
                    own_cap = (
                        raw_item_max
                        if isinstance(raw_item_max, int)
                        and not isinstance(raw_item_max, bool)
                        else None
                    )
                    if own_cap is None or own_cap > eff_cap:
                        unreturned.extend(cur_un)
                        break
                tag = "，未完可续读" if item.more else ""
                block = f"[{idx}/{total_items}] {item.head}{tag}"
                if item.body:
                    block += f"\n{item.body}"
                extra_failed = (
                    [f"#{idx} {item.rel or '(缺少 path)'}"] if item.error else []
                )
                candidate = (
                    prefix
                    + "\n"
                    + "\n".join(blocks + [block])
                    + footer_text(rest_un, extra_failed)
                )
                if len(candidate) > SEARCH_OUTPUT_CAP:
                    unreturned.extend(cur_un)
                    break
                blocks.append(block)
                remaining_shared -= item.body_chars
                failed.extend(extra_failed)
                if item.more:
                    truncated = True

            tail = footer_text(unreturned, [])
            body_joined = "\n".join(blocks)
            text = prefix + ("\n" + body_joined if body_joined else "") + tail
            return _limit(
                text,
                SEARCH_OUTPUT_CAP,
                "输出超限：调小各文件的 max_chars，或拆分 files 后分批读取。",
            )

        rel = str(kwargs.get("path", "") or "").strip()
        if not rel:
            return _err("请提供 path 或 files。")
        try:
            top_chars = (
                _strict_int(kwargs["max_chars"], "max_chars")
                if kwargs.get("max_chars") is not None
                else 8000
            )
        except ValueError as exc:
            return _err(str(exc))
        if top_chars <= 0:
            return _err("max_chars 必须是正整数。")
        cfg_chars = _cfg_positive_int(cfg.get("max_read_chars", 32000), 32000)
        item = self._read_entry(
            root,
            {
                "path": rel,
                "start_line": kwargs.get("start_line"),
                "end_line": kwargs.get("end_line"),
                "max_chars": None,
            },
            min(top_chars, cfg_chars),
        )
        text = f"{item.head}\n{item.body}" if item.body else item.head
        next_hint = (
            "输出超限：调小 max_chars，从正文末行行号重新读取；"
            "若指定了 end_line，保持原终点。"
        )
        return _limit(f"{_stamp(root)}[{src}] " + text, SEARCH_OUTPUT_CAP, next_hint)

    def _read_entry(self, root: str, entry: dict, budget_cap: int) -> _ReadItem:
        """读单个条目，区分正常、空文件、跨尾、起点越界、非法范围和预算截断。"""
        rel = str(entry.get("path", "") or "").strip()
        if not rel:
            return _ReadItem(rel, "缺少文件路径 path", "", False, True)
        abs_path = _contain(root, rel)
        if abs_path is None:
            return _ReadItem(rel, f"{rel}: 路径越界或非法", "", False, True)
        if not os.path.isfile(abs_path):
            return _ReadItem(rel, f"{rel}: 文件不存在", "", False, True)
        param_err = ""
        try:
            item_max = entry.get("max_chars")
            max_chars = (
                budget_cap if item_max is None else _strict_int(item_max, "max_chars")
            )
            max_chars = min(max_chars, budget_cap)
            if max_chars <= 0 or budget_cap <= 0:
                raise ValueError("max_chars 必须是正整数")
            start_raw = entry.get("start_line")
            start = 1 if start_raw is None else _strict_int(start_raw, "start_line")
            if start < 1:
                raise ValueError("start_line 必须是正整数")
            raw_end = entry.get("end_line")
            bounded = raw_end is not None
            end_val = None
            if bounded:
                end_val = _strict_int(raw_end, "end_line")
                if end_val == 0:
                    raise ValueError("end_line 不能为 0（最后一行请用 -1）")
        except ValueError as exc:
            param_err = str(exc)

        try:
            with open(abs_path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            return _ReadItem(rel, f"{rel}: 读取失败（{reason}）", "", False, True)

        total = len(lines)
        if param_err:
            return _ReadItem(
                rel, f"{rel}: {param_err}（共 {total} 行）", "", False, True
            )
        if total == 0:
            return _ReadItem(rel, f"{rel}（空文件，共 0 行）", "", False)
        if start > total:
            return _ReadItem(
                rel,
                f"{rel}: start_line 超出文件范围（共 {total} 行），请按实际行号重新定位",
                "",
                False,
                True,
            )

        cross_eof = False
        if bounded:
            stop = total + 1 + end_val if end_val < 0 else end_val
            if stop < 1:
                return _ReadItem(
                    rel,
                    f"{rel}: end_line 超出有效行范围（共 {total} 行）",
                    "",
                    False,
                    True,
                )
            if stop < start:
                return _ReadItem(
                    rel,
                    f"{rel}: end_line 小于 start_line（共 {total} 行）",
                    "",
                    False,
                    True,
                )
            cross_eof = stop > total
            stop = min(stop, total)
        else:
            stop = total

        out: list[str] = []
        used = 0
        first_piece_len = 0
        for i in range(start, stop + 1):
            piece = f"{i}: {_clip_line(lines[i - 1].rstrip())}\n"
            if i == start:
                first_piece_len = len(piece)
            if used + len(piece) > max_chars:
                break
            out.append(piece)
            used += len(piece)

        if not out:
            return _ReadItem(
                rel,
                f"{rel}: max_chars 预算不足，无法完整显示第 {start} 行"
                f"（至少需 {first_piece_len} 字符，请调大 max_chars 后重试）",
                "",
                False,
                True,
            )

        end = start + len(out) - 1
        body = "".join(out)
        if end >= stop:
            if cross_eof:
                head = f"{rel}（已到文件末尾，共 {total} 行）"
            else:
                head = (
                    rel if bounded else f"{rel}（共 {total} 行，显示 {start}-{end} 行）"
                )
            return _ReadItem(rel, head, body, False, body_chars=used)

        nxt = end + 1
        if bounded:
            end_hint = raw_end if cross_eof else stop
            body += (
                f"\n（请求区间未显示完整，续读：start_line={nxt}&end_line={end_hint}）"
            )
            return _ReadItem(rel, rel, body, True, body_chars=used)
        left_lines = stop - end
        left_chars = sum(len(x) for x in lines[end:stop])
        pages = max(1, -(-left_chars // max(max_chars, 1)))
        page_end = min(stop, nxt + max(1, len(out)) - 1)
        head = (
            f"{rel}（共 {total} 行，显示 {start}-{end} 行，还剩 {left_lines} 行未读"
            f"（约 {left_chars} 字符，按当前 max_chars 估计还需 {pages} 次）；"
            f"续读：start_line={nxt}（读到文件末尾则用"
            f" start_line={nxt}&end_line={stop}，只读下一页用"
            f" start_line={nxt}&end_line={page_end}）"
        )
        return _ReadItem(rel, head, body, True, body_chars=used)


@dataclass
class SelfGlobTool(FunctionTool[AstrAgentContext]):
    name: str = "self_glob"
    description: str = (
        "Find file paths by filename or source-relative path globs, not by "
        "content or regex. Comma-separated patterns are supported. Confirm "
        "uncertain filenames here before passing paths to self_read or LSP tools; "
        "use self_search to search file contents."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Exact configured data source name",
                },
                "pattern": {
                    "type": "string",
                    "description": (
                        "Filename or source-relative globs, comma-separated; "
                        "default *. *.cs matches basenames at any depth; "
                        "src/*.cs matches source-relative paths, not file contents."
                    ),
                },
                "max": {
                    "type": "integer",
                    "description": "Max entries returned; default 100",
                },
            },
            "required": ["source"],
        }
    )
    plugin_ref: Any = None

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        cfg = self.plugin_ref.config if self.plugin_ref else {}
        picked = _pick_source(kwargs, cfg)
        if isinstance(picked, str):
            return picked
        src, root = picked
        patterns = _parse_file_globs(kwargs.get("pattern"))
        limit = max(1, min(int(kwargs.get("max", 100) or 100), 500))
        rels: list[str] = []
        scanned = 0
        deadline = time.monotonic() + SEARCH_TIMEOUT_SECONDS
        incomplete = False
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                if scanned >= MAX_SCAN_FILES or time.monotonic() > deadline:
                    incomplete = True
                    break
                rel = os.path.relpath(os.path.join(dirpath, fn), root).replace(
                    "\\", "/"
                )
                if not _matches_file_globs(rel, patterns):
                    continue
                rels.append(rel)
                scanned += 1
            if incomplete:
                break
        rels.sort()
        total = len(rels)
        shown = rels[:limit]
        head = f"{_stamp(root)}[{src}] 匹配 {total} 个文件"
        if incomplete:
            head += "（扫描超时/达到上限，结果可能不全）"
        if not shown:
            return f"{head}，无匹配文件。"
        body = "\n".join(shown)
        if total > len(shown):
            rest = total - len(shown)
            pages = max(1, -(-rest // max(limit, 1)))
            body += (
                f"\n…（其余 {rest} 个未显示，按 max={limit} 估计还需 {pages} 页；"
                f"建议收窄 pattern，如加前缀）"
            )
        return _limit(
            head + "\n" + body,
            SEARCH_OUTPUT_CAP,
            "输出超限：收窄 pattern（如加前缀 Card*）后重列。",
        )


@dataclass
class SelfSymbolsTool(FunctionTool[AstrAgentContext]):
    name: str = "self_symbols"
    description: str = (
        "Search symbols in a language-server workspace. Requires a server on "
        "PATH and a project file for C#. Pass a known source-relative path to "
        "select its nearest project and open the file. Roslyn cold empty results "
        "automatically wait for project readiness and retry once; initialization, "
        "waiting and queries share a 90-second total budget. For an empty result "
        "in a loaded project, check the name and scope with self_search."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Exact configured data source name",
                },
                "query": {
                    "type": "string",
                    "description": (
                        "Symbol name or fragment, not a question. If no matches, check "
                        "spelling and project scope with self_search."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Existing source-relative file, not a glob. Selects its "
                        "nearest project and opens it, possibly starting a cold "
                        "client. Roslyn readiness and one retry are handled "
                        "automatically within the shared 90-second budget."
                    ),
                },
                "ext": {
                    "type": "string",
                    "description": "Optional language extension (e.g. cs); auto-detected from the source by default",
                },
                "max": {
                    "type": "integer",
                    "description": "Max entries returned; default 30",
                },
            },
            "required": ["source", "query"],
        }
    )
    plugin_ref: Any = None

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        cfg = self.plugin_ref.config if self.plugin_ref else {}
        picked = _pick_source(kwargs, cfg)
        if isinstance(picked, str):
            return picked
        _src, root = picked
        rel_path = str(kwargs.get("path", "")).strip()
        abs_path = None
        if rel_path:
            abs_path = _contain(root, rel_path)
            if abs_path is None:
                return _err("路径越界或非法（拒绝绝对路径与 ..）。")
            if not os.path.isfile(abs_path):
                return _err(f"文件不存在：{rel_path}")
        ext_hint = os.path.splitext(abs_path)[1].lstrip(".").lower() if abs_path else ""
        if not ext_hint:
            if not self.plugin_ref._lsp_ext_cache.get(root):
                self.plugin_ref._lsp_ext_cache[root] = guess_ext(root)
            ext_hint = self.plugin_ref._lsp_ext_cache.get(root)
        query = str(kwargs.get("query", "")).strip()
        if not query:
            return _err("query 为空。")
        limit = max(1, min(int(kwargs.get("max", 30) or 30), 100))
        client = None
        deadline = time.monotonic() + SYMBOL_QUERY_TIMEOUT_SECONDS

        async def query_symbols():
            nonlocal client
            selected = await _lsp_client(
                self.plugin_ref, kwargs, root, ext_hint, path=abs_path
            )
            if isinstance(selected, str):
                return selected
            client = selected
            return await client.symbols(
                query,
                timeout=max(0, deadline - time.monotonic()),
                path=abs_path,
            )

        try:
            result = await asyncio.wait_for(
                query_symbols(), timeout=SYMBOL_QUERY_TIMEOUT_SECONDS
            )
        except LSP_TIMEOUT_ERRORS:
            if client is None:
                message = "语言服务器初始化尚未完成"
            elif not client.workspace_ready:
                message = "Roslyn 项目加载尚未完成"
            else:
                message = "符号查询超时"
            return _err(
                f"{message}（{SYMBOL_QUERY_TIMEOUT_SECONDS} 秒总预算）；"
                "可稍后重试或用 self_search 文本核对。"
            )
        except Exception as exc:  # noqa: BLE001 - LSP 异常需转成用户可读错误
            return _err(f"符号搜索失败：{exc}")
        if isinstance(result, str):
            return result
        items = result if isinstance(result, list) else []
        lines: list[str] = []
        for item in items[:limit]:
            loc = item.get("location", {})
            abs_path = uri_to_path(loc.get("uri", ""))
            if not abs_path.startswith(os.path.realpath(root)):
                continue
            rel = os.path.relpath(abs_path, root).replace("\\", "/")
            line1 = loc.get("range", {}).get("start", {}).get("line", 0) + 1
            kind = SYMBOL_KINDS.get(item.get("kind"), "symbol")
            lines.append(f"{rel}:{line1}: [{kind}] {item.get('name', '')}")
        head = f"符号 {query!r} 命中 {len(lines)} 条"
        if not lines:
            head += "（可用 self_search 核对名称和项目范围）"
        return head + "\n" + "\n".join(lines)


@dataclass
class SelfRefsTool(FunctionTool[AstrAgentContext]):
    name: str = "self_refs"
    description: str = (
        "Find semantic references in the selected file's loaded project(s), "
        "including the declaration. Use source-relative path and 1-based line "
        "from search/read results. Pass symbol explicitly when the line contains "
        "keywords or multiple names. A declaration-only result can be correct."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Exact configured data source name",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Existing source-relative file from self_glob/search; "
                        "selects its nearest project. References cover loaded "
                        "projects only and include the declaration."
                    ),
                },
                "line": {
                    "type": "integer",
                    "description": "1-based line number where the symbol appears",
                },
                "symbol": {
                    "type": "string",
                    "description": (
                        "Exact identifier on this line; recommended when keywords "
                        "or multiple names occur. If omitted, the first word of "
                        "at least 3 characters is used."
                    ),
                },
                "ext": {
                    "type": "string",
                    "description": "Optional language extension (e.g. cs)",
                },
                "max": {
                    "type": "integer",
                    "description": "Max entries returned; default 50",
                },
            },
            "required": ["source", "path", "line"],
        }
    )
    plugin_ref: Any = None

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        return await self._run("refs", kwargs)

    async def _run(self, mode: str, kwargs: dict) -> str:
        cfg = self.plugin_ref.config if self.plugin_ref else {}
        picked = _pick_source(kwargs, cfg)
        if isinstance(picked, str):
            return picked
        _src, root = picked
        rel = str(kwargs.get("path", "")).strip()
        abs_path = _contain(root, rel)
        if abs_path is None:
            return _err("路径越界或非法（拒绝绝对路径与 ..）。")
        if not os.path.isfile(abs_path):
            return _err(f"文件不存在：{rel}")
        line1 = int(kwargs.get("line", 0) or 0)
        line_text = _line_text(abs_path, line1)
        if not line_text:
            return _err(f"{rel} 第 {line1} 行不存在或为空。")
        located = _locate(line_text, str(kwargs.get("symbol", "")).strip() or None)
        if located is None:
            return _err("该行找不到可定位的标识符，请用 symbol 参数指明。")
        symbol, col = located
        ext_hint = os.path.splitext(abs_path)[1].lstrip(".").lower()
        if not ext_hint:
            if not self.plugin_ref._lsp_ext_cache.get(root):
                self.plugin_ref._lsp_ext_cache[root] = guess_ext(root)
            ext_hint = self.plugin_ref._lsp_ext_cache.get(root)
        client = await _lsp_client(
            self.plugin_ref, kwargs, root, ext_hint, path=abs_path
        )
        if isinstance(client, str):
            return client
        char = to_utf16_char(line_text, col)
        limit = max(1, min(int(kwargs.get("max", 50) or 50), 200))
        root_real = os.path.realpath(root)
        try:
            if mode == "refs":
                result = await client.references(
                    abs_path, line1 - 1, char, include_decl=True
                )
            else:
                result = await client.definition(abs_path, line1 - 1, char)
        except Exception as exc:  # noqa: BLE001 - LSP 异常需转成用户可读错误
            return _err(f"语言服务器查询失败：{exc}")
        body = _format_locations(root, result, limit, root_real)
        head = f"符号 {symbol!r} 的{('定义' if mode == 'def' else '引用')}："
        if not body:
            return head + " 无结果（若服务器刚启动，可稍后重试）。"
        return _limit(
            head + "\n" + body,
            SEARCH_OUTPUT_CAP,
            "输出超限：调小 max 只看前几条，或换个更具体的 symbol 重查。",
        )


@dataclass
class SelfDefTool(FunctionTool[AstrAgentContext]):
    name: str = "self_def"
    description: str = (
        "Jump to a symbol definition in the selected file's loaded workspace. "
        "Use source-relative path and 1-based line from search/read results. "
        "Pass symbol explicitly when the line contains keywords or multiple names."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Exact configured data source name",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Existing source-relative file from self_glob/search; "
                        "selects its nearest project and searches the loaded workspace."
                    ),
                },
                "line": {
                    "type": "integer",
                    "description": "1-based line number where the symbol appears",
                },
                "symbol": {
                    "type": "string",
                    "description": (
                        "Exact identifier on this line; recommended when keywords "
                        "or multiple names occur. If omitted, the first word of "
                        "at least 3 characters is used."
                    ),
                },
                "ext": {
                    "type": "string",
                    "description": "Optional language extension (e.g. cs)",
                },
            },
            "required": ["source", "path", "line"],
        }
    )
    plugin_ref: Any = None

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        return await SelfRefsTool(plugin_ref=self.plugin_ref)._run("def", kwargs)


def _limit(text: str, max_chars: int, next_hint: str = "") -> str:
    """在硬上限 max_chars 内截断，优先保留完整行，并计入截断提示本身的长度。"""
    if len(text) <= max_chars:
        return text
    tail = "\n…（输出超限被截断，共 " + str(len(text)) + " 字符）"
    if next_hint:
        tail += " " + next_hint
    keep = max_chars - len(tail)
    if keep <= 0:
        return tail[:max_chars]
    prefix = text[:keep]
    nl = prefix.rfind("\n")
    if nl > 0:
        prefix = prefix[:nl]
    return prefix + tail


class SelfFileSearchPlugin(star.Star):
    """白名单代码搜索插件。"""

    def __init__(self, context: star.Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self.lsp = LSPManager(int(config.get("lsp_idle_minutes", 10) or 10))
        self._lsp_ext_cache: dict[str, str | None] = {}
        # frecency 走 AstrBot 自带的插件 KV 存储（Star 已混入 PluginKVStoreMixin），
        # 不自己落盘：跨重载保留、无并发写竞争。
        self.kv: dict = {}
        self.kv_ready = False
        self._kv_task = None
        self._kv_tasks: set = set()  # 持有异步落盘任务引用，防止被 GC 提前回收
        if config.get("frecency_enabled", True):
            self._kv_task = asyncio.create_task(self._load_kv())
        sources = _sources(config)
        if not sources:
            # 全部数据源停用（含 AstrBot 白名单开关）时不注册工具，
            # 免得机器人面对五个永远报错的工具白白耗上下文。
            logger.info(
                "astrbot_plugin_self_file_search: no enabled data source, tools not registered"
            )
            return
        logger.debug(f"self file search: enabled sources: {sorted(sources)}")
        context.add_llm_tools(
            SelfSearchTool(plugin_ref=self),
            SelfReadTool(plugin_ref=self),
            SelfGlobTool(plugin_ref=self),
            SelfSymbolsTool(plugin_ref=self),
            SelfRefsTool(plugin_ref=self),
            SelfDefTool(plugin_ref=self),
        )
        logger.info(
            "astrbot_plugin_self_file_search: registered "
            "self_search/self_read/self_glob/self_symbols/self_refs/self_def"
        )

    async def _load_kv(self) -> None:
        try:
            raw = await self.get_kv_data("frecency", {}) or {}
            self.kv = _gc_frecency(raw)
            self.kv_ready = True
            # 如果 GC 裁掉了内容，回写一次，别让本体存着旧的大对象
            if len(self.kv) != len(raw) or sum(len(v) for v in self.kv.values()) != sum(
                len(v) for v in raw.values()
            ):
                await self.put_kv_data("frecency", self.kv)
            logger.debug(
                f"frecency loaded: {len(self.kv)} buckets, "
                f"{sum(len(v) for v in self.kv.values())} entries"
            )
        except Exception as exc:  # noqa: BLE001 - KV 读取失败时降级为不排序，不能让插件起不来
            logger.warning(f"frecency load failed, ranking disabled: {exc}")
            self.kv_ready = False

    async def _save_kv(self, src: str, data: dict) -> None:
        if not self.kv_ready:
            return
        try:
            # data 为空说明该桶被 GC 清掉了，同步移除
            if data:
                self.kv[_frecency_key(src)] = data
            else:
                self.kv.pop(_frecency_key(src), None)
            await self.put_kv_data("frecency", self.kv)
        except Exception as exc:  # noqa: BLE001 - KV 写入失败只影响排序持久化，不影响本次结果
            logger.warning(f"frecency save failed: {exc}")

    async def terminate(self) -> None:
        if self._kv_task and not self._kv_task.done():
            self._kv_task.cancel()
        for t in list(self._kv_tasks):
            t.cancel()
        self._kv_tasks.clear()
        # 插件卸载/停用时清掉自己的 KV，不给 AstrBot 本体留垃圾
        try:
            await self.delete_kv_data("frecency")
            self.kv, self.kv_ready = {}, False
            logger.info("astrbot_plugin_self_file_search: frecency KV cleared")
        except Exception as exc:  # noqa: BLE001 - 卸载清理失败只记日志，不阻塞关闭流程
            logger.warning(f"frecency KV cleanup failed: {exc}")
        await self.lsp.shutdown()
