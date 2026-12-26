# SPDX-License-Identifier: MIT
"""Per-model compaction budgets for the pinned DSH request-pressure contract."""
from __future__ import annotations

import re

SUMMARY_CEILING = 65536
TAIL_BUDGET_PATCH_ID = "cmp6-provider-tail-v1"

_TAIL_CALL = "const range = selectCompactableRange(agent.session, measurement, spec.retainTokens)"
_TAIL_PATCH = "// CMP-6: convert the provider budget to the meter's surface units."


def patch_tail_budget(source: str) -> str:
    """Apply CMP-6 at the pinned rc.2 pressure path, in TS or built JS."""
    # Upstream: eamars/deepseek-harness@c7f87fccbcfbcd669b5b638e7af04d34baea4b70 (MIT).
    updated_call = _TAIL_CALL.replace("spec.retainTokens", "retainTokens")
    matches = list(re.finditer(r"^([ \t]*)" + re.escape(_TAIL_CALL) + r"(;?)$", source, re.MULTILINE))
    if not matches and source.count(_TAIL_PATCH) == 1 and source.count(updated_call) == 1:
        return source
    if len(matches) != 1 or _TAIL_PATCH in source:
        raise ValueError("Pinned DSH pressure compaction shape changed; review the CMP-6 backport")
    match, = matches
    indent, semicolon = match.groups()
    replacement = "\n".join(indent + line for line in (
        _TAIL_PATCH,
        "const { baseline, surfaceTokens, surfaceDeltaTokens } = measurement" + semicolon,
        'const retainTokens = baseline.kind === "usage" && baseline.tokens > 0',
        "  ? Math.floor(spec.retainTokens * (surfaceTokens - surfaceDeltaTokens) / baseline.tokens)",
        "  : spec.retainTokens" + semicolon,
        updated_call + semicolon,
    ))
    return source[:match.start()] + replacement + source[match.end():]


def model_policy(provider, model):
    # Input and output share a window. DSH also subtracts headroom before
    # deciding to compact; its default 64K cannot fit every small model.
    window, output = model['context_window'], model['max_tokens']
    available = window - output
    if available < 1024:
        raise ValueError('Model output reservation leaves too little room for safe automatic compaction')
    headroom = min(SUMMARY_CEILING, max(256, available // 4))
    threshold = min(window // 2, available - headroom)
    return {'provider': provider, 'model': model['name'],
            'headroomTokens': headroom,
            'maxTokens': min(SUMMARY_CEILING, output, headroom),
            'retainTokens': min(available // 4, max(0, (threshold - 1) // 2))}


def configure_plugins(plugins, policies):
    """Cover QQ/action and the owner's standard preset, without adding tools."""
    for plugin in plugins:
        if not isinstance(plugin, dict):
            continue
        if plugin.get('name') == '@deepseek-ai/dsh-compaction-basic':
            plugin.setdefault('config', {}).update(maxTokens=SUMMARY_CEILING, modelPolicies=policies)
        nested = plugin.get('config')
        if isinstance(nested, list):
            configure_plugins(nested, policies)
