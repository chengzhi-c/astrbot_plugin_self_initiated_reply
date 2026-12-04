"""配置单源契约：CONFIG_SPECS ↔ 前端声明；前端可写键必须可读写。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _models_module():
    from .host_stubs import install_astrbot_stubs, load_package

    install_astrbot_stubs()
    return load_package("selfreply_config_sot_package", "models")


def _fe_writable_keys() -> set[str]:
    html = (ROOT / "pages" / "主动回复设置" / "index.html").read_text(encoding="utf-8")
    keys = set(re.findall(r'data-config-key="([a-z0-9_]+)"', html))
    assert keys, "index.html has no data-config-key declarations"
    return keys


def test_fe_writable_keys_match_panel_surfaces() -> None:
    """前端可写键必须等于规格表里标了 panel 的键，两边不得各写一份。"""
    models = _models_module()
    panel = {spec.key for spec in models.panel_config_specs()}
    writable = _fe_writable_keys()
    assert writable == panel, (
        f"FE data-config-key 与 panel 面漂移："
        f"FE 独有 {sorted(writable - panel)}，panel 独有 {sorted(panel - writable)}"
    )
    assert "patrol_inactive_after_sec" not in writable


def _run_form_js(source: str, payload):
    node = shutil.which("node")
    if node is None:
        pytest.skip("跨前后端行为测试需要 Node.js")
    module = (ROOT / "pages" / "主动回复设置" / "config-form.mjs").as_uri()
    script = (
        f"import * as form from {json.dumps(module)};\n"
        "import { readFileSync } from 'node:fs';\n"
        "const input = JSON.parse(readFileSync(0, 'utf8'));\n"
        f"console.log(JSON.stringify({source}));"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(result.stdout)


async def test_documented_prompt_variables_render_in_preview_and_decision(tmp_path) -> None:
    from .test_decision_maker import _make_decision, _state

    html = (ROOT / "pages" / "主动回复设置" / "index.html").read_text(encoding="utf-8")
    block = html.split('<dl class="variable-list">', 1)[1].split("</dl>", 1)[0]
    keys = re.findall(r"<dt>\{([a-z_]+)\}</dt>", block)
    assert keys, "帮助面板未列出提示词变量"
    template = "\n".join(f"{{{key}}}" for key in keys)
    preview = _run_form_js("form.renderPromptTemplateHtml(input)", template)
    _, models, maker, *_ = _make_decision(tmp_path, {"decision_prompt_template": template})
    state = _state(models, recent=[("user", "周末一起出门吗", 900.0)])

    prompt = await maker.build_decision_prompt("qq:GroupMessage:1", state, "message_delay")

    for key in keys:
        assert f'title="变量 {{{key}}}"' in preview, f"预览未替换 {key}"
        assert f"{{{key}}}" not in prompt, f"后端未替换 {key}"


def test_frontend_whitelist_illegal_chars_match_backend() -> None:
    """同批输入实际经过页面校验与后端规范化，比较接受/拒绝结果。"""
    models = _models_module()
    probes = [f"a{chr(code)}b" for code in range(32)] + [
        'a"b',
        "a'b",
        "a\\b",
        "ok",
        "qq:GroupMessage:1",
        "a,b",
        "a，b",
    ]
    frontend = _run_form_js(
        "input.map(value => form.validateWhitelistLines(value).length === 0)", probes
    )
    spec = models.CONFIG_SPEC_BY_KEY["whitelist_sessions"]
    backend = []
    for probe in probes:
        try:
            models.normalize_string_list(spec, [probe], mode="api")
        except ValueError:
            backend.append(False)
        else:
            backend.append(True)
    drifted = [
        probe for probe, front, back in zip(probes, frontend, backend, strict=True) if front != back
    ]
    assert not drifted, f"白名单前后端校验结果不同：{drifted!r}"


def test_frontend_whitelist_max_count_matches_backend() -> None:
    """白名单恰好达到后端容量时正常显示，超出时提示截断。"""
    models = _models_module()
    limit = models.MAX_WHITELIST_SIZE
    inputs = ["\n".join(f"session-{i}" for i in range(count)) for count in (limit, limit + 1)]
    at_limit, over_limit = _run_form_js(
        "input.map(value => form.summarizeWhitelist(value))", inputs
    )
    assert "超过" not in at_limit
    assert f"超过 {limit} 条上限" in over_limit


def _webapi_module():
    from .host_stubs import install_astrbot_stubs, load_package

    install_astrbot_stubs()
    return load_package("selfreply_config_sot_package", "webapi")


def test_frontend_theme_values_match_backend() -> None:
    """前端主题轮换表必须等于后端 ``ui/theme`` 接受的集合。

    两侧各列一份合法值时漂移是静默的：后端多一个值，前端永远切不到那里；前端多一个
    值，提交被拒后主题只在本次页面生效，下次冷启动回退成旧值。
    """
    webapi = _webapi_module()
    theme = (ROOT / "pages" / "主动回复设置" / "theme.mjs").read_text(encoding="utf-8")
    match = re.search(r"const THEME_CYCLE = \[([^\]]*)\];", theme)
    assert match, "THEME_CYCLE not found in theme.mjs"
    frontend = {item.strip().strip("'\"") for item in match.group(1).split(",") if item.strip()}
    backend = set(webapi.UI_THEME_VALUES)
    assert frontend == backend, (
        f"前后端主题取值漂移：前端独有 {sorted(frontend - backend)}，"
        f"后端独有 {sorted(backend - frontend)}"
    )


def test_frontend_number_bounds_match_panel_specs() -> None:
    """自定义页 number 控件的 min/max/step 必须等于规格表。"""
    models = _models_module()
    html = (ROOT / "pages" / "主动回复设置" / "index.html").read_text(encoding="utf-8")
    seen: set[str] = set()
    drift: list[str] = []
    for tag in re.findall(r"<input\b[^>]*>", html):
        if 'type="number"' not in tag:
            continue
        control = re.search(r'id="(\w+)"', tag)
        key_match = re.search(r'data-config-key="([a-z0-9_]+)"', tag)
        raw_min = re.search(r'min="([^\"]+)"', tag)
        raw_max = re.search(r'max="([^\"]+)"', tag)
        raw_step = re.search(r'step="([^\"]+)"', tag)
        assert control is not None, f"number control without id: {tag}"
        assert key_match is not None, f"HTML number #{control.group(1)} has no data-config-key"
        assert raw_min is not None and raw_max is not None, (
            f"HTML number #{control.group(1)} lacks bounds"
        )
        key = key_match.group(1)
        spec = models.CONFIG_SPEC_BY_KEY[key]
        seen.add(key)
        if float(raw_min.group(1)) != float(spec.minimum):
            drift.append(f"{key}: HTML min={raw_min.group(1)} spec={spec.minimum}")
        if float(raw_max.group(1)) != float(spec.maximum):
            drift.append(f"{key}: HTML max={raw_max.group(1)} spec={spec.maximum}")
        html_step = None if raw_step is None else float(raw_step.group(1))
        spec_step = None if spec.step is None else float(spec.step)
        if html_step != spec_step:
            drift.append(f"{key}: HTML step={html_step} spec={spec_step}")
        if ("data-integer" in tag) != (spec.kind == "int"):
            drift.append(f"{key}: HTML data-integer vs spec kind={spec.kind}")
    missing = [
        spec.key
        for spec in models.panel_config_specs()
        if spec.kind in {"int", "float"} and spec.key not in seen
    ]
    assert not missing, f"panel 数值键没有 HTML number 控件：{missing}"
    assert not drift, "HTML number 边界与规格表漂移：\n" + "\n".join(drift)


def test_frontend_prompt_textarea_maxlength_matches_backend() -> None:
    """提示词输入框 maxlength 必须等于后端 max_len，防超长整段被后端拒收。"""
    models = _models_module()
    html = (ROOT / "pages" / "主动回复设置" / "index.html").read_text(encoding="utf-8")
    tag = re.search(r'<textarea\b[^>]*id="decisionPromptInput"[^>]*>', html)
    assert tag is not None, "HTML 缺少 decisionPromptInput"
    maxlength = re.search(r'maxlength="(\d+)"', tag.group(0))
    assert maxlength is not None, "decisionPromptInput 缺少 maxlength"
    spec = models.CONFIG_SPEC_BY_KEY["decision_prompt_template"]
    assert int(maxlength.group(1)) == spec.max_len, (
        f"textarea maxlength={maxlength.group(1)} spec={spec.max_len}"
    )


def _provider_manual_control_keys(html: str) -> dict[str, str]:
    """页面上的 Provider 控件：data-config-key → data-provider-manual 取值。

    手填框是控件的一部分，但 ``data-provider-manual="off"`` 的键只允许从宿主
    Provider 列表里选，不提供手填输入。两者必须按同一张规格表对齐。
    """
    controls: dict[str, str] = {}
    for tag in re.findall(r'<div\b[^>]*class="provider-field"[^>]*>', html):
        key_match = re.search(r'data-config-key="([a-z0-9_]+)"', tag)
        if not key_match:
            continue
        manual = re.search(r'data-provider-manual="([^"]+)"', tag)
        controls[key_match.group(1)] = manual.group(1) if manual else "on"
    return controls


def test_frontend_provider_controls_match_backend_specs() -> None:
    """Provider 控件集合与手填框上限都必须由规格表派生。

    后端读取时按 ``MAX_PROVIDER_ID_LEN`` 截断，前端不设上限时用户填超长值会拿到
    「保存成功、重载后值被改写」而无提示。数量也从规格表派生：新增一个
    select_provider 面的键而页面少一个控件时判红，控件缺少手填框时同样判红。
    """
    models = _models_module()
    html = (ROOT / "pages" / "主动回复设置" / "index.html").read_text(encoding="utf-8")
    controls = _provider_manual_control_keys(html)
    expected = {
        spec.key for spec in models.panel_config_specs() if spec.special == "select_provider"
    }
    assert set(controls) == expected, (
        f"Provider 控件与规格表不符：页面 {sorted(controls)}，规格表 {sorted(expected)}"
    )

    manual_inputs = re.findall(r'<input\b[^>]*class="provider-manual-input"[^>]*>', html)
    handfill = {key for key, mode in controls.items() if mode != "off"}
    assert len(manual_inputs) == len(handfill), (
        f"手填 Provider 输入数量与可手填控件不符：页面 {len(manual_inputs)}，"
        f"期望 {sorted(handfill)}"
    )
    for tag in manual_inputs:
        element_id = re.search(r'id="(\w+)"', tag)
        maxlength = re.search(r'maxlength="(\d+)"', tag)
        assert maxlength is not None, f"{element_id and element_id.group(1)} 缺少 maxlength"
        assert int(maxlength.group(1)) == models.MAX_PROVIDER_ID_LEN, (
            f"手填 Provider maxlength={maxlength.group(1)} 后端上限={models.MAX_PROVIDER_ID_LEN}"
        )


def _html_enum_options(html: str) -> dict[str, set[str]]:
    """取 HTML 里每个 enum 控件的 option 值集合（按 data-config-key 归组）。"""
    options: dict[str, set[str]] = {}
    for select in re.findall(r"<select\b[^>]*>[\s\S]*?</select>", html):
        key_match = re.search(r'data-config-key="([a-z0-9_]+)"', select)
        if not key_match:
            continue
        options[key_match.group(1)] = {
            value for value in re.findall(r'<option value="([^"]*)"', select)
        }
    return options


def test_frontend_enum_options_match_panel_specs() -> None:
    """enum 控件的 option 集合必须等于规格表 options（逐项，不多不少）。

    number 的 min/max/step 早有守卫，enum 此前没有：后端新增一个取值而页面
    选不到时，用户只能靠手改配置文件，面板 silently 少一个合法值。
    """
    models = _models_module()
    html = (ROOT / "pages" / "主动回复设置" / "index.html").read_text(encoding="utf-8")

    expected = {
        spec.key: set(spec.options) for spec in models.panel_config_specs() if spec.kind == "enum"
    }
    actual = _html_enum_options(html)
    assert actual == expected, (
        f"HTML enum 选项与规格表漂移：页面独有 {sorted(set(actual) - set(expected))}，"
        f"规格表独有 {sorted(set(expected) - set(actual))}；"
        f"值差异 {sorted((k, v, actual.get(k)) for k, v in expected.items() if actual.get(k) != v)}"
    )


def test_frontend_whitelist_item_maxlen_matches_backend() -> None:
    """前后端在相同条目长度上接受或拒绝输入。"""
    models = _models_module()
    limit = models.MAX_STRING_LIST_ITEM_LEN
    inputs = ["s" * length for length in (limit, limit + 1)]
    assert _run_form_js(
        "input.map(value => form.validateWhitelistLines(value).length === 0)", inputs
    ) == [True, False]
    spec = models.CONFIG_SPEC_BY_KEY["whitelist_sessions"]
    assert models.normalize_string_list(spec, [inputs[0]], mode="api") == [inputs[0]]
    with pytest.raises(ValueError, match="条目过长"):
        models.normalize_string_list(spec, [inputs[1]], mode="api")
