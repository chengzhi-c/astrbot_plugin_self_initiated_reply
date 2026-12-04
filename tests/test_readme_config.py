"""README 配置说明与实际配置一致。"""

from __future__ import annotations

import functools
import pathlib
import re

from .host_stubs import load_modules

REPO = pathlib.Path(__file__).resolve().parents[1]


@functools.cache
def _facts():
    (models,) = load_modules("selfreply_readme_config", "models")
    specs = {spec.key: spec for spec in models.CONFIG_SPECS}
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    section = readme.split("### 常用配置项", 1)[1].split("\n---\n", 1)[0]
    return specs, section


def _key_names(text: str) -> list[str]:
    """配置段里出现的反引号小写名（数字范围与枚举取值不算）。"""
    literals = {"random", "model", "always", "off", "balanced"}
    return [token for token in re.findall(r"`([a-z][a-z0-9_]*)`", text) if token not in literals]


def _table_rows(section: str) -> list[tuple[str, str]]:
    """(键名, 整行) 列表，只取配置表的正文数据行。"""
    rows = []
    for line in section.splitlines():
        if not line.startswith("| ") or set(line) <= set("|- "):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if cells[0] == "配置项":
            continue
        names = _key_names(cells[0])
        if names:
            rows.append((names[0], line))
    return rows


def test_config_section_cites_only_real_keys() -> None:
    specs, section = _facts()
    unknown = sorted(set(_key_names(section)) - set(specs))
    assert not unknown, f"配置段出现不存在的键名：{unknown}"


def test_table_numeric_defaults_match_specs() -> None:
    """文档中的数值默认与配置规格一致。"""
    specs, section = _facts()
    rows = _table_rows(section)
    assert rows, "配置表里没有一个键名"
    for key, line in rows:
        spec = specs[key]
        if spec.kind in ("int", "float"):
            found = re.search(r"默认\s*`([0-9.]+)`", line)
            assert found, f"{key} 行缺「默认 `值`」：{line}"
            assert float(found.group(1)) == float(spec.default), f"{key} 的默认值与 SPECS 不符"
