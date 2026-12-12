"""config 域：配置读写、定点替换、顺序重排与版本管理。

写回原则（保护 300 行调参注释）：
- 只改命中键那一行的值 token，注释/空行/缩进/其他行原样保留；
- symbols 以 code 为锚，只改 mode 行，禁改 code/name/period；
- buy_filter 重排以「键行 + 其上连续注释行」为原子单元整体搬移，块外字节不动；
- 写前先 yaml.safe_load 校验，再原子替换（os.replace）；失败回滚，绝不留下半写文件。

版本管理：每次成功写回生成一个完整快照到 data/config_versions/，并记入 index.json；
rollback_to(id) 用历史快照覆盖当前文件，并再追加一条版本记录（不删历史）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

from domains.common.utils import PROJECT_DIR, load_config
from domains.config.schema import READONLY


VERSION_DIR = PROJECT_DIR / "data" / "config_versions"
INDEX_PATH = VERSION_DIR / "index.json"
MAX_VERSIONS = 30


# ---------------------------------------------------------------- 读取
def read_config(path: str | Path | None = None) -> dict:
    return load_config(path)


# ---------------------------------------------------------------- 文本定位工具
def _key_line_re(key: str, indent: int) -> re.Pattern:
    """匹配数据行：恰好 indent 空格 + key:，后面是值或行尾。跳过注释。"""
    return re.compile(rf'^({" " * indent}){re.escape(key)}:\s*(.*)$')


def _find_block(lines: list[str], top_key: str) -> tuple[int, int]:
    """返回顶层块 [start, end) 行区间（start 为该键行）。"""
    start = next((i for i, ln in enumerate(lines)
                  if re.match(rf'^{re.escape(top_key)}:\s*(#.*)?$', ln)), None)
    if start is None:
        raise ValueError(f"配置块不存在: {top_key}")
    end = next((i for i in range(start + 1, len(lines))
                if re.match(r'^\S', lines[i])), len(lines))
    return start, end


def _replace_scalar(lines: list[str], top: str, key: str, value) -> bool:
    """替换 top 块内 key 行的值 token，保留行内注释。返回是否改动。"""
    start, end = _find_block(lines, top)
    pat = _key_line_re(key, 2)
    for i in range(start + 1, end):
        m = pat.match(lines[i])
        if not m:
            continue
        rest = m.group(2)
        # 拆出行内注释（# 前至少有一个空格，避免切到字符串里的 #）
        cm = re.match(r'^(.*?)(\s+#.*)?$', rest)
        val_part = cm.group(1) if cm else rest
        comment = cm.group(2) or "" if cm else ""
        new_val = _fmt(value)
        if val_part == new_val:
            return False
        lines[i] = f"{m.group(1)}{key}: {new_val}{comment}\n"
        return True
    raise ValueError(f"键不存在: {top}.{key}")


def _fmt(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        # 含特殊字符时加引号
        if value == "" or re.search(r'[:#\[\]{}]', value) or value.strip() != value:
            return json.dumps(value, ensure_ascii=False)
        return value
    return str(value)


# ---------------------------------------------------------------- diff 预览
def preview_diff(changes: list[dict]) -> list[dict]:
    """生成改动预览：每项 {group,key,old,new}。changes 项含 group/key/value。"""
    cfg = read_config()
    out = []
    for ch in changes:
        group, key, value = ch["group"], ch["key"], ch["value"]
        section = _get_section(cfg, group)
        old = _get_path(section, key)
        out.append({"group": group, "key": key, "old": old, "new": value})
    return out


def _get_section(cfg: dict, group: str):
    if group == "symbols":
        return cfg.get("symbols") or []
    return cfg.get(group) or {}


def _get_path(obj, dotted: str):
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


# ---------------------------------------------------------------- 版本管理
def _version_dir(path: Path | None = None) -> Path:
    return VERSION_DIR


def _load_index() -> list[dict]:
    if not INDEX_PATH.exists():
        return []
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (ValueError, OSError):
        return []


def _save_index(index: list[dict]) -> None:
    VERSION_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=VERSION_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False, indent=2)
        os.replace(tmp, INDEX_PATH)
    finally:
        if Path(tmp).exists():
            Path(tmp).unlink()


def history() -> list[dict]:
    """版本列表（新→旧）：{id, ts, summary, file}。"""
    return list(reversed(_load_index()))


def get_version(version_id: int) -> dict:
    item = next((v for v in _load_index() if v["id"] == version_id), None)
    if not item:
        raise ValueError(f"版本不存在: {version_id}")
    path = VERSION_DIR / item["file"]
    if not path.exists():
        raise ValueError(f"版本快照缺失: {version_id}")
    return {**item, "content": path.read_text(encoding="utf-8")}


def _record_version(content: str, summary: str) -> dict:
    index = _load_index()
    vid = (max((v["id"] for v in index), default=0) + 1)
    fname = f"config.v{vid:04d}.yaml"
    VERSION_DIR.mkdir(parents=True, exist_ok=True)
    (VERSION_DIR / fname).write_text(content, encoding="utf-8")
    item = {
        "id": vid,
        "ts": datetime.now().isoformat(timespec="seconds"),
        "summary": summary,
        "file": fname,
    }
    index.append(item)
    # 只保留最近 MAX_VERSIONS 个快照文件
    if len(index) > MAX_VERSIONS:
        for old in index[:-MAX_VERSIONS]:
            p = VERSION_DIR / old["file"]
            if p.exists():
                p.unlink()
        index = index[-MAX_VERSIONS:]
    _save_index(index)
    return item


# ---------------------------------------------------------------- 原子写
def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    finally:
        if Path(tmp).exists():
            Path(tmp).unlink()


# ---------------------------------------------------------------- 写回主入口
def apply_changes(changes: list[dict], config_path: str | Path | None = None,
                  summary: str = "") -> dict:
    """应用改动并写回。

    changes 项支持两类：
      - {group, key, value}：定点替换标量（group=symbols/key='<code>.mode' 特殊处理）
      - {action: 'reorder', group: 'buy_filter', order: [id,...]}：重排块内键序
    返回 {ok, version, diff_count}。
    """
    path = Path(config_path) if config_path else (PROJECT_DIR / "config.yaml")
    original = path.read_text(encoding="utf-8")

    # 先做版本快照（改动前状态），再应用
    lines = original.splitlines(keepends=True)

    for ch in changes:
        if ch.get("action") == "reorder":
            _reorder_block(lines, ch["group"], ch["order"])
        elif ch.get("group") == "symbols":
            if ch.get("col", "mode") != "mode":
                raise ValueError(f"symbols 仅可改 mode，收到: {ch.get('col')}")
            _set_symbol_mode(lines, ch["key"], ch["value"])
        else:
            full_key = f"{ch['group']}.{ch['key']}"
            if full_key in READONLY:
                raise ValueError(f"只读项禁止修改: {full_key}")
            _replace_scalar(lines, ch["group"], ch["key"], ch["value"])

    new_content = "".join(lines)
    # 校验：YAML 可解析且顶层是 dict
    parsed = yaml.safe_load(new_content)
    if not isinstance(parsed, dict):
        raise ValueError("写回后配置不是映射结构，已中止")

    # 校验符号字段未被误改
    _verify_symbols_unchanged(read_config(), parsed)

    _atomic_write(path, new_content)
    ver = _record_version(original, summary or f"配置改动 {len(changes)} 项")
    return {"ok": True, "version": ver["id"], "diff_count": len(changes)}


def _verify_symbols_unchanged(before: dict, after: dict) -> None:
    b = {str(s.get("code")): s for s in (before.get("symbols") or [])}
    a = {str(s.get("code")): s for s in (after.get("symbols") or [])}
    if set(b) != set(a):
        raise ValueError("标的集合发生变化，已中止写回")
    for code in b:
        for f in ("name", "period"):
            if b[code].get(f) != a[code].get(f):
                raise ValueError(f"标的 {code} 的 {f} 被改动，已中止写回")


def _set_symbol_mode(lines: list[str], code: str, mode: str) -> None:
    """symbols 内以 code 为锚，改该标的的 mode 行。"""
    if mode not in ("trade", "observe"):
        raise ValueError(f"非法 mode: {mode}")
    start, end = _find_block(lines, "symbols")
    code_pat = re.compile(rf'^\s+- code:\s*["\']?{re.escape(code)}["\']?\s*(#.*)?$')
    hit = None
    for i in range(start + 1, end):
        if code_pat.match(lines[i]):
            hit = i
            break
    if hit is None:
        raise ValueError(f"标的不存在: {code}")
    # mode 行在 code 块内（下一段 - code 或块尾之前）
    stop = next((j for j in range(hit + 1, end) if re.match(r'^\s+- code:', lines[j])), end)
    mode_pat = re.compile(r'^(\s+)mode:\s*(.*)$')
    for i in range(hit + 1, stop):
        m = mode_pat.match(lines[i])
        if m:
            cm = re.match(r'^(.*?)(\s+#.*)?$', m.group(2))
            comment = cm.group(2) or "" if cm else ""
            lines[i] = f"{m.group(1)}mode: {mode}{comment}\n"
            return
    raise ValueError(f"标的 {code} 缺 mode 行")


def _reorder_block(lines: list[str], group: str, order: list[str]) -> None:
    """按 id（点号路径的下划线形式）重排块内键行；注释随键行整体搬移。"""
    start, end = _find_block(lines, group)
    body = lines[start + 1:end]
    # 切分：块首引导注释（第一个顶层键之前的纯注释/空行）保留不动；
    # 之后每个单元 = 顶层键行 + 其后所有行（子键/续注释）直到下一顶层键行。
    # 这样续注释随其键整体搬移，YAML 结构不被拆散。
    def is_top(ln: str) -> bool:
        return bool(re.match(r'^  \w[\w.]*:', ln))  # 恰好 2 空格 + 键

    first = next((i for i, ln in enumerate(body) if is_top(ln)), len(body))
    preamble = body[:first]
    units: list[tuple[str, list[str]]] = []
    i = first
    while i < len(body):
        key = body[i].strip().split(":", 1)[0]
        j = i + 1
        while j < len(body) and not is_top(body[j]):
            j += 1
        units.append((key.replace(".", "_"), body[i:j]))
        i = j
    by_id = {ident: u for ident, u in units}
    if set(order) != set(by_id):
        raise ValueError(f"重排 id 集合不匹配: 缺失={set(by_id)-set(order)} 多余={set(order)-set(by_id)}")
    new_body = preamble + [ln for ident in order for ln in by_id[ident]]
    lines[start + 1:end] = new_body


def rollback_to(version_id: int, config_path: str | Path | None = None) -> dict:
    """回滚到指定版本：用快照覆盖 config，并追加一条新版本记录。"""
    ver = get_version(version_id)
    path = Path(config_path) if config_path else (PROJECT_DIR / "config.yaml")
    current = path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(ver["content"])
    if not isinstance(parsed, dict):
        raise ValueError("目标版本快照不是映射结构")
    _atomic_write(path, ver["content"])
    new_ver = _record_version(current, f"回滚到 v{version_id}")
    return {"ok": True, "version": new_ver["id"], "rolled_back_to": version_id}
