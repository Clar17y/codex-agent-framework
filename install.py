#!/usr/bin/env python3
"""Install the framework using Python 3.11+ and the standard library only."""
import argparse
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import uuid

from scripts.provider_runner import (
    GEMINI_IMPLEMENT_MODEL,
    default_activity_effort,
    retired_antigravity_model,
    validate_activity_registry,
)

BEGIN_MARKER = '<!-- BEGIN CODEX MULTI-PROVIDER FRAMEWORK -->'
END_MARKER = '<!-- END CODEX MULTI-PROVIDER FRAMEWORK -->'
CLAUDE_BEGIN_MARKER = '<!-- BEGIN CLAUDE MULTI-PROVIDER FRAMEWORK -->'
CLAUDE_END_MARKER = '<!-- END CLAUDE MULTI-PROVIDER FRAMEWORK -->'
ROLE_FILES = (
    'complex-implementer', 'correctness-gate', 'docs-researcher', 'explorer',
    'implementer', 'planner', 'quality-gate-max', 'refactor-auditor',
    'reviewer', 'security-reviewer', 'structured-thinker', 'test-engineer', 'verifier',
)

# Claude skills authored for Claude Code; framework-simplify is derived from
# skills/simplify through claude/derived.toml.
CLAUDE_SKILLS = ('route-activity', 'ask-codex', 'ask-gemini', 'ask-muse')
SHARED_SKILLS = ('jev-search', 'jev-review')
# Both resolve to the install root; Codex-authored files use the first.
ROOT_PLACEHOLDERS = ('{{CODEX_ROOT}}', '{{CLAUDE_ROOT}}')
MANIFEST = 'agent-framework/install-manifest.json'
ROUTING_EXAMPLE = 'routing.example.json'
ROUTING_VERSION = 20
# Antigravity's catalog has its own model IDs and is not part of this upgrade.
CLAUDE_V20_MODEL_UPGRADES = {
    'claude-opus-5-5': 'claude-opus-5-6',
    'claude-sonnet-5-5': 'claude-sonnet-5-6',
}
# v20 also moved every packaged OpenAI route to one model, so the profile names
# now describe effort. Frozen definitions identify untouched saved profiles.
RETIRED_OPENAI_PROFILES = {
    'openai-sol': {'provider': 'openai', 'model': 'gpt-6.1-sol', 'effort': 'medium'},
    'openai-sol-high': {'provider': 'openai', 'model': 'gpt-6.1-sol', 'effort': 'high'},
    'openai-luna': {'provider': 'openai', 'model': 'gpt-6-luna', 'effort': 'medium'},
}
OPENAI_V20_RENAMES = {
    'openai-sol': 'openai-astra-medium',
    'openai-sol-high': 'openai-astra',
    'openai-luna': 'openai-astra-low',
}
DIRECT_CLAUDE_PROFILES = ('claude-opus', 'claude-opus-high', 'claude-sonnet', 'claude-sonnet-high')
HOSTS = {
    # Codex keeps its historical layout and behaviour byte for byte.
    'codex': {'label': 'Codex', 'env': 'CODEX_HOME', 'default_dir': '.codex',
              'policy': 'GLOBAL_POLICY.md', 'instructions': 'AGENTS.md',
              'markers': (BEGIN_MARKER, END_MARKER, 'CODEX'), 'routing_overlay': None, 'derived': None,
              'sources': (), 'protect_user_files': False,
              'restart': 'Start a new Codex task to discover the installed roles and skills.'},
    # Claude Code reads ~/.claude/CLAUDE.md, ~/.claude/agents/*.md and
    # ~/.claude/skills/<name>/SKILL.md (CLAUDE_CONFIG_DIR relocates them).
    # Its routing replaces only the top-level keys in its overlay, and its
    # roles and simplify skill are rendered from the Codex sources.
    'claude': {'label': 'Claude', 'env': 'CLAUDE_CONFIG_DIR', 'default_dir': '.claude',
               'policy': 'claude/CLAUDE_POLICY.md', 'instructions': 'CLAUDE.md',
               'markers': (CLAUDE_BEGIN_MARKER, CLAUDE_END_MARKER, 'CLAUDE'),
               'routing_overlay': 'claude/routing.overlay.json', 'derived': 'claude/derived.toml',
               'sources': ('claude/CLAUDE_POLICY.md', 'claude/routing.overlay.json', 'claude/derived.toml',
                           *(f'claude/skills/{name}/SKILL.md' for name in CLAUDE_SKILLS)),
               # Users keep personal agents and skills beside ours.
               'protect_user_files': True,
               'restart': 'Start a new Claude Code session to discover the installed roles and skills.'},
}


class InstallError(Exception):
    pass


class PreflightError(InstallError):
    pass


class InstallLockError(InstallError):
    pass


def check_path(path, *, directory=False):
    """Check the lexical path before resolving links, including missing leaves."""
    for component in [*reversed(path.parents), path]:
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise PreflightError(f'Refusing linked path: {component}. Use a physical path outside linked/synced folders; for source packages on macOS, try --source "$(pwd -P)".')
        expected_dir = component != path or directory
        if expected_dir and not stat.S_ISDIR(info.st_mode):
            raise PreflightError(f'Expected directory: {component}')
        if not expected_dir and not stat.S_ISREG(info.st_mode):
            raise PreflightError(f'Expected regular file: {component}')


def read_text(path):
    # Preserve surrounding personal instructions, including BOM and CRLF bytes.
    try:
        return path.read_bytes().decode('utf-8')
    except UnicodeDecodeError as exc:
        raise PreflightError(f'Expected UTF-8 text in {path}: {exc}') from exc


def validate_agents_markers(agents_path, markers=(BEGIN_MARKER, END_MARKER, 'CODEX')):
    begin_marker, end_marker, tag = markers
    content = read_text(agents_path) if agents_path.exists() else ''
    begins = list(re.finditer(re.escape(begin_marker), content))
    ends = list(re.finditer(re.escape(end_marker), content))
    marker_comments = re.findall(r'<!--[ \t]*(?:BEGIN|END)[ \t]+' + tag + r' MULTI-PROVIDER FRAMEWORK', content, re.I)
    if len(begins) != len(ends) or len(begins) > 1 or len(marker_comments) != len(begins) + len(ends):
        raise PreflightError(f'Ambiguous or malformed policy markers: {agents_path}')
    if not begins:
        return None, None
    if begins[0].start() > ends[0].start():
        raise PreflightError(f'Reversed policy markers: {agents_path}')
    return begins[0].start(), ends[0].end()


def generate_agents_content(path, policy, markers=(BEGIN_MARKER, END_MARKER, 'CODEX')):
    content = read_text(path) if path.exists() else ''
    start, end = validate_agents_markers(path, markers)
    block = f'{markers[0]}\n{policy.rstrip()}\n{markers[1]}'
    if start is not None:
        return content[:start] + block + content[end:]
    separator = '\n\n' if content and not content.endswith('\n\n') else ''
    return content + separator + block + '\n'


def collect_sources(source, host='codex'):
    """Explicit core files make incomplete source packages fail before mutation."""
    names = ['GLOBAL_POLICY.md', 'task-template.json', 'README.md',
             'routing.example.json', 'install.py', 'scripts/provider_runner.py',
             'agents/framework-reader.md',
             'scripts/test_provider_runner.py', 'scripts/test_install.py',
             'scripts/test_activity_dispatch.py', 'scripts/run_tests.py', 'scripts/test_run_tests.py',
             'scripts/test_muse_provider.py', 'scripts/mercury_provider.py', 'scripts/mercury_reader.py',
             'scripts/test_mercury_provider.py', 'scripts/test_mercury_reader.py', 'docs/FRAMEWORK.md',
             'scripts/jev_client.py', 'scripts/jev_search.py', 'scripts/jev_review.py',
             'scripts/test_jev_client.py', 'scripts/test_jev_search.py', 'scripts/test_jev_review.py']
    names += [f'agents/{name}.toml' for name in ROLE_FILES]
    names += [f'skills/{name}/SKILL.md' for name in ('ask-gemini', 'ask-claude', 'ask-muse', 'route-activity', 'simplify',
                                                  'jev-search', 'jev-review')]
    # Optional maintained templates, never recursive installation of state or logs.
    names += [p.relative_to(source).as_posix() for p in (source / 'docs').glob('*')
              if p.suffix in ('.md', '.json')]
    names += HOSTS[host]['sources']
    files = sorted(set(names))
    for name in files:
        path = source / name
        check_path(path)
        if not path.is_file():
            raise PreflightError(f'Required source file missing: {path}')
    return files


MUSE_PROFILE_DEFAULTS = {
    'complex': {'model': 'muse-wonder-full-1.0', 'effort': 'medium'},
    'escalation': {'model': 'muse-wonder-full-1.0', 'effort': 'high'},
}
MUSE_EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')


# Frozen packaged chains, matched only against their actual schema version.
V12_ACTIVITY_DEFAULTS = {
    'orchestration': ['openai-sol', 'claude-opus', 'muse-full', 'claude-sonnet', 'gemini-flash', 'muse-wonder'],
    'planning': ['openai-sol', 'claude-opus', 'muse-full', 'claude-sonnet', 'gemini-flash-high'],
    'exploration': ['openai-luna', 'claude-haiku', 'gemini-flash', 'muse-wonder'],
    'implementation': ['gemini-flash', 'muse-wonder', 'claude-sonnet', 'openai-sol'],
    'implementation_complex': ['openai-sol-high', 'muse-full', 'claude-opus', 'claude-sonnet-high', 'gemini-flash-high'],
    'implementation_long_horizon': ['muse-full', 'claude-opus', 'openai-sol-high', 'claude-sonnet-high', 'gemini-flash-high'],
    'test_design': ['openai-sol', 'claude-opus', 'muse-full', 'claude-sonnet', 'gemini-flash'],
    'testing': ['openai-sol', 'claude-sonnet', 'gemini-flash', 'muse-wonder'],
    'verification': ['openai-luna', 'gemini-flash', 'claude-haiku', 'muse-wonder'],
    'independent_review': ['claude-opus', 'openai-sol', 'muse-full', 'claude-sonnet', 'gemini-flash-high', 'muse-wonder'],
    'security_review': ['claude-opus-high', 'openai-sol-high', 'muse-full-high', 'claude-sonnet-high', 'gemini-flash-high'],
    'refactor_audit': ['openai-luna', 'claude-sonnet', 'gemini-flash', 'muse-wonder'],
    'documentation': ['gemini-flash', 'openai-luna', 'claude-haiku', 'muse-wonder'],
    'docs_research': ['gemini-flash', 'openai-luna', 'claude-haiku', 'muse-wonder'],
    'deep_review': ['openai-astra', 'claude-opus-high', 'muse-full-high', 'openai-sol-high', 'gemini-flash-high'],
}



# Frozen previous package chains: upgrade decisions must not depend on model names alone.
V13_ACTIVITY_DEFAULTS = {'orchestration': ['openai-sol',
                   'agy-opus',
                   'claude-opus',
                   'gemini-argon',
                   'muse-full',
                   'claude-sonnet',
                   'gemini-flash',
                   'muse-wonder'],
 'planning': ['openai-sol',
              'agy-opus',
              'gemini-argon',
              'claude-opus',
              'muse-full',
              'claude-sonnet',
              'gemini-flash-high'],
 'exploration': ['gemini-flash', 'openai-luna', 'agy-sonnet', 'claude-haiku', 'muse-wonder'],
 'implementation': ['gemini-flash', 'agy-sonnet', 'muse-wonder', 'claude-sonnet', 'gemini-argon', 'openai-sol'],
 'implementation_complex': ['openai-sol-high',
                            'agy-opus',
                            'gemini-argon-high',
                            'muse-full',
                            'claude-opus',
                            'claude-sonnet-high',
                            'gemini-flash-high'],
 'implementation_long_horizon': ['muse-full',
                                 'agy-opus',
                                 'gemini-argon-high',
                                 'claude-opus',
                                 'openai-sol-high',
                                 'claude-sonnet-high',
                                 'gemini-flash-high'],
 'test_design': ['openai-sol',
                 'agy-opus',
                 'gemini-argon',
                 'claude-opus',
                 'muse-full',
                 'claude-sonnet',
                 'gemini-flash'],
 'testing': ['gemini-flash', 'openai-sol', 'agy-sonnet', 'claude-sonnet', 'muse-wonder'],
 'verification': ['gemini-flash', 'openai-luna', 'agy-sonnet', 'claude-haiku', 'muse-wonder'],
 'independent_review': ['agy-opus',
                        'gemini-argon',
                        'claude-opus',
                        'openai-sol',
                        'muse-full',
                        'claude-sonnet',
                        'gemini-flash',
                        'muse-wonder'],
 'security_review': ['agy-opus-high',
                     'gemini-argon-high',
                     'claude-opus-high',
                     'openai-sol-high',
                     'muse-full-high',
                     'claude-sonnet-high',
                     'gemini-flash-high'],
 'refactor_audit': ['openai-luna', 'agy-sonnet', 'gemini-argon', 'claude-sonnet', 'gemini-flash', 'muse-wonder'],
 'documentation': ['gemini-flash', 'agy-sonnet', 'openai-luna', 'claude-haiku', 'muse-wonder'],
 'docs_research': ['gemini-flash', 'gemini-argon', 'openai-luna', 'claude-haiku', 'muse-wonder'],
 'deep_review': ['openai-astra',
                 'agy-opus-high',
                 'gemini-argon-high',
                 'claude-opus-high',
                 'muse-full-high',
                 'openai-sol-high',
                 'gemini-flash-high'],
 'structured_thinking': ['claude-sonnet', 'agy-sonnet', 'openai-sol', 'gemini-flash', 'muse-wonder']}

CLAUDE_PRE_HYDROGEN_DEFAULTS = {'orchestration': ['claude-opus', 'muse-full', 'openai-sol', 'gemini-flash'],
 'planning': ['claude-opus', 'muse-full', 'openai-sol', 'gemini-flash-high'],
 'exploration': ['gemini-flash', 'muse-wonder', 'claude-haiku', 'openai-luna'],
 'implementation': ['gemini-flash', 'muse-wonder', 'claude-sonnet', 'openai-luna'],
 'implementation_complex': ['muse-full',
                            'claude-opus',
                            'openai-sol-high',
                            'claude-sonnet-high',
                            'gemini-flash-high'],
 'implementation_long_horizon': ['muse-full',
                                 'claude-opus',
                                 'openai-sol-high',
                                 'claude-sonnet-high',
                                 'gemini-flash-high'],
 'test_design': ['muse-full', 'claude-sonnet', 'openai-sol', 'gemini-flash-high'],
 'testing': ['gemini-flash', 'muse-wonder', 'claude-sonnet', 'openai-luna'],
 'verification': ['gemini-flash', 'muse-wonder', 'claude-haiku', 'openai-luna'],
 'independent_review': ['openai-sol',
                        'muse-full',
                        'claude-opus',
                        'gemini-flash-high',
                        'claude-sonnet',
                        'muse-wonder'],
 'security_review': ['openai-sol-high', 'claude-opus-high', 'muse-full-high', 'gemini-flash-high'],
 'refactor_audit': ['gemini-flash', 'muse-wonder', 'openai-luna', 'claude-sonnet'],
 'documentation': ['gemini-flash', 'muse-wonder', 'claude-haiku', 'openai-luna'],
 'docs_research': ['gemini-flash', 'claude-haiku', 'muse-wonder', 'openai-luna'],
 'deep_review': ['claude-opus-high', 'openai-astra', 'muse-full-high', 'openai-sol-high', 'gemini-flash-high']}


# The v13 Claude overlay added the same structured-thinking order as Codex.
CLAUDE_V13_ACTIVITY_DEFAULTS = {
    **CLAUDE_PRE_HYDROGEN_DEFAULTS,
    'structured_thinking': V13_ACTIVITY_DEFAULTS['structured_thinking'],
}
# v15 retained each host's v13 priorities and added Hydrogen for implementation.
V15_ACTIVITY_DEFAULTS = copy.deepcopy(V13_ACTIVITY_DEFAULTS)
V15_ACTIVITY_DEFAULTS['implementation'].insert(0, 'gemini-hydrogen')
CLAUDE_V15_ACTIVITY_DEFAULTS = copy.deepcopy(CLAUDE_V13_ACTIVITY_DEFAULTS)
CLAUDE_V15_ACTIVITY_DEFAULTS['implementation'].insert(0, 'gemini-hydrogen')

def _v16_activity_defaults(v15):
    """Reconstruct the released v16 routes from the frozen v15 routes."""
    hydrogen = {'gemini-flash': 'gemini-hydrogen', 'gemini-flash-high': 'gemini-hydrogen-high'}
    result = {}
    for activity, previous in v15.items():
        chain = []
        for profile in previous:
            preferred = hydrogen.get(profile)
            if preferred and preferred not in previous:
                chain.append(preferred)
            chain.append(profile)
        result[activity] = chain
    return result


V16_ACTIVITY_DEFAULTS = _v16_activity_defaults(V15_ACTIVITY_DEFAULTS)
CLAUDE_V16_ACTIVITY_DEFAULTS = _v16_activity_defaults(CLAUDE_V15_ACTIVITY_DEFAULTS)


def _v17_activity_defaults(v16):
    """Reconstruct the released Neon routes from each host's v16 priorities."""
    result = copy.deepcopy(v16)
    high_slots = {
        'planning': 0,
        'implementation_complex': 1,
        'test_design': 1,
        'implementation_long_horizon': 2,
    }
    for name, chain in result.items():
        if name in high_slots:
            chain.insert(high_slots[name], 'gemini-neon-high')
        elif name in ('orchestration', 'structured_thinking', 'independent_review',
                      'security_review', 'deep_review'):
            hydrogen = next(profile for profile in chain
                            if profile in ('gemini-hydrogen', 'gemini-hydrogen-high'))
            neon = 'gemini-neon' if name == 'independent_review' else 'gemini-neon-high'
            chain.insert(chain.index(hydrogen), neon)
        elif name == 'refactor_audit':
            chain.insert(2 if chain[0] == 'gemini-hydrogen' else 1, 'gemini-neon')
        else:
            chain.append('gemini-neon')
    result['implementation'].insert(-1, 'gemini-neon-orchestrator')
    for name in ('implementation_complex', 'implementation_long_horizon'):
        result[name].append('gemini-neon-orchestrator')
    return result


V17_ACTIVITY_DEFAULTS = _v17_activity_defaults(V16_ACTIVITY_DEFAULTS)
CLAUDE_V17_ACTIVITY_DEFAULTS = _v17_activity_defaults(CLAUDE_V16_ACTIVITY_DEFAULTS)


def _v18_activity_defaults(v17):
    """Reconstruct the last packaged routes that included Flash and Argon."""
    result = copy.deepcopy(v17)
    for name in ('exploration', 'testing', 'verification', 'documentation'):
        chain = result[name]
        chain.insert(chain.index('gemini-hydrogen'), 'gemini-helium')
    result['implementation'].append('gemini-helium-high')
    return result


V18_ACTIVITY_DEFAULTS = _v18_activity_defaults(V17_ACTIVITY_DEFAULTS)
CLAUDE_V18_ACTIVITY_DEFAULTS = _v18_activity_defaults(CLAUDE_V17_ACTIVITY_DEFAULTS)
LEGACY_GEMINI_MODEL = 'gemini-3.8-flash-medium'
RETIRED_GEMINI_PROFILES = {
    'gemini-flash': {'provider': 'gemini', 'model': LEGACY_GEMINI_MODEL, 'effort': 'medium'},
    'gemini-flash-high': {'provider': 'gemini', 'model': 'gemini-3.8-flash-high', 'effort': 'high'},
    'gemini-argon': {'provider': 'gemini', 'model': 'gemini-4-argon-medium', 'effort': 'medium'},
    'gemini-argon-high': {'provider': 'gemini', 'model': 'gemini-4-argon-high', 'effort': 'high'},
}


def retired_gemini_profile(profile):
    return (isinstance(profile, dict) and profile.get('provider') == 'gemini' and
            retired_antigravity_model(profile.get('model')))


def upgrade_direct_claude_model(entry):
    """Move a packaged 5.5 pin to 5.6, leaving aliases and custom models alone."""
    model = entry.get('model')
    if isinstance(model, str):
        entry['model'] = CLAUDE_V20_MODEL_UPGRADES.get(model, model)


def migrate_activity_defaults(config, example, target_version, *, claude_host=False):
    """Promote only recognized packaged chains with untouched relevant selections.

    Inspect both old and replacement profiles before filling missing defaults, so
    an unused disabled/custom profile is never activated by a schema upgrade.
    Legacy Gemini pins remain authoritative for routine implementation as well.
    """
    profiles, activities = config['profiles'], config['activities']
    defaults = {**RETIRED_GEMINI_PROFILES, **RETIRED_OPENAI_PROFILES, **example['profiles']}
    previous = (CLAUDE_PRE_HYDROGEN_DEFAULTS if claude_host else V12_ACTIVITY_DEFAULTS)
    accumulated = CLAUDE_V13_ACTIVITY_DEFAULTS if claude_host else V13_ACTIVITY_DEFAULTS
    v17 = CLAUDE_V17_ACTIVITY_DEFAULTS if claude_host else V17_ACTIVITY_DEFAULTS
    v18 = CLAUDE_V18_ACTIVITY_DEFAULTS if claude_host else V18_ACTIVITY_DEFAULTS
    hydrogen = copy.deepcopy(previous)
    hydrogen['implementation'] = ['gemini-hydrogen', *previous['implementation']]
    # v14 released the v12 priorities with Hydrogen added; v13 was the
    # accumulated Antigravity snapshot. A lookalike from another version is
    # an operator choice, not evidence of an untouched package.
    historical = {
        13: accumulated,
        14: hydrogen,
        15: CLAUDE_V15_ACTIVITY_DEFAULTS if claude_host else V15_ACTIVITY_DEFAULTS,
        16: CLAUDE_V16_ACTIVITY_DEFAULTS if claude_host else V16_ACTIVITY_DEFAULTS,
    }
    # v17 is the conservative baseline for inferring missing chains in newer files.
    snapshot = historical.get(target_version, previous if target_version < 13 else v17)

    def unchanged(name):
        if name not in profiles:
            return True
        saved = profiles[name]
        if not isinstance(saved, dict) or name not in defaults:
            return False
        # Compare the implied effort just as the dispatcher will resolve it.
        reference = defaults[name]
        implied = default_activity_effort(reference.get('provider'), reference.get('model'))
        saved = {'effort': implied, 'enabled': True, **saved}
        packaged = {'effort': implied, 'enabled': True, **reference}
        return saved == packaged

    def enabled(profile):
        saved = profiles.get(profile, defaults.get(profile))
        if profile not in profiles:
            # A disabled Sol or Luna profile also opts out of its replacement.
            for old, new in OPENAI_V20_RENAMES.items():
                if new == profile and isinstance(profiles.get(old), dict):
                    saved = profiles[old]
        # Leave malformed profiles for registry validation to diagnose.
        return not isinstance(saved, dict) or saved.get('enabled', True)

    def eligible(name, old, new):
        if not all(unchanged(profile) for profile in set(old) | set(new)):
            return False
        if name == 'implementation':
            gemini = config['providers']['gemini']
            # For an absent activity, infer the chain from the effective legacy
            # model. An old effort override still protects an existing chain.
            return (gemini.get('model') == GEMINI_IMPLEMENT_MODEL and
                    (name not in activities or gemini.get('effort', 'medium') == 'medium'))
        return True

    for name, replacement in example['activities'].items():
        missing = name not in activities
        if not missing and (target_version >= 18 or activities[name] != snapshot.get(name)):
            continue
        old = snapshot.get(name, replacement)
        prior_default = v17.get(name, replacement)
        if 19 <= target_version <= ROUTING_VERSION:
            # Rebuild missing activities without reviving a repurposed old name.
            old = prior_default = [p for p in prior_default if p not in RETIRED_GEMINI_PROFILES]
        if missing:
            # Judge a rebuilt chain by the renamed profile unless the old one is saved.
            old, prior_default = (
                list(dict.fromkeys(OPENAI_V20_RENAMES.get(p, p) if p not in profiles else p for p in chain))
                for chain in (old, prior_default))
        # Check the full historical v18 route for alterations before promoting
        # older stock chains. The saved v18 chains themselves need only pruning.
        compared = [*v18.get(name, []), *replacement] if target_version < 19 else replacement
        if eligible(name, old, compared):
            candidate = replacement
        elif eligible(name, old, prior_default):
            # A saved Helium customization can block v18 while leaving v17 safe.
            candidate = prior_default
        elif not missing:
            continue
        else:
            # Missing activities are optional. Infer only safe prior routes;
            # never activate an unused disabled/custom newly added selection.
            added = set(old) - set(previous.get(name, []))
            candidate = [profile for profile in old
                         if profile not in added or unchanged(profile)]
            # A missing activity must not bypass a saved Flash selection
            # with Hydrogen, or activate a customized/disabled Hydrogen.
            for hydrogen, flash in (('gemini-hydrogen', 'gemini-flash'),
                                    ('gemini-hydrogen-high', 'gemini-flash-high')):
                if name == 'implementation' or not unchanged(flash) or not unchanged(hydrogen):
                    candidate = [profile for profile in candidate if profile != hydrogen]
        if missing:
            candidate = [profile for profile in candidate if enabled(profile) and
                         not retired_gemini_profile(profiles.get(profile, defaults.get(profile)))]
        if candidate or not missing:
            activities[name] = copy.deepcopy(candidate)


def rename_openai_routes(config, default_profiles, target_version):
    """Move untouched Sol and Luna routes to Astra, keeping customized ones."""
    profiles, activities = config['profiles'], config['activities']

    def stock(name, reference):
        saved = profiles.get(name, reference)
        return isinstance(saved, dict) and (
            {'effort': 'medium', 'enabled': True, **saved} == {'effort': 'medium', 'enabled': True, **reference})

    renames = {}
    if target_version <= ROUTING_VERSION:
        for old, new in OPENAI_V20_RENAMES.items():
            # A definition saved at v20 or later is the operator's own.
            if old in profiles and target_version >= 20:
                continue
            if (new in default_profiles and stock(old, RETIRED_OPENAI_PROFILES[old]) and
                    stock(new, default_profiles[new])):
                renames[old] = new
    for name, chain in activities.items():
        # Leave malformed chains intact for the registry validator.
        if (not isinstance(chain, list) or not all(isinstance(profile, str) for profile in chain) or
                len(chain) != len(set(chain))):
            continue
        activities[name] = chain = list(dict.fromkeys(renames.get(profile, profile) for profile in chain))
        for profile in chain:
            if profile in RETIRED_OPENAI_PROFILES:
                profiles.setdefault(profile, copy.deepcopy(RETIRED_OPENAI_PROFILES[profile]))
    for old in renames:
        profiles.pop(old, None)


def retire_gemini_routes(config):
    profiles, activities = config['profiles'], config['activities']
    retired = {name: profile for name, profile in profiles.items() if retired_gemini_profile(profile)}
    # Check retired definitions before discarding them. Disabled entries are
    # valid definitions and can be removed along with their references.
    validate_activity_registry({**config, 'profiles': retired, 'activities': {}})
    removed = retired.keys() | (RETIRED_GEMINI_PROFILES.keys() - profiles.keys())
    for name, chain in activities.items():
        # Leave malformed chains intact for the registry validator.
        if (isinstance(chain, list) and all(isinstance(profile, str) for profile in chain) and
                len(chain) == len(set(chain)) and removed.intersection(chain)):
            remaining = [profile for profile in chain if profile not in removed]
            if not remaining:
                raise PreflightError(
                    f'Activity {name} only references retired Gemini profiles. '
                    f'Choose a supported profile in activities.{name}, or use --refresh-routing '
                    'to restore the packaged routing.'
                )
            activities[name] = remaining
    for name in retired:
        del profiles[name]


def merge_muse_profiles(entry, source_defaults):
    """Fill missing Muse profile defaults; reject malformed saved profiles.

    Profiles override only model/effort. Explicit operator values win;
    invalid shapes raise PreflightError before any file is written.
    """
    defaults = source_defaults.get('muse', {}).get('profiles') if isinstance(source_defaults.get('muse'), dict) else None
    if not isinstance(defaults, dict):
        defaults = MUSE_PROFILE_DEFAULTS
    profiles = entry.get('profiles')
    if profiles is None:
        entry['profiles'] = copy.deepcopy(defaults)
        return
    if not isinstance(profiles, dict):
        raise PreflightError('Invalid routing entry: muse profiles must be an object. Repair providers.muse.profiles or use --refresh-routing.')
    unknown = sorted(set(profiles) - set(MUSE_PROFILE_DEFAULTS))
    if unknown:
        raise PreflightError(f'Invalid routing entry: unknown muse profiles {unknown}; expected complex/escalation.')
    for name, fallback in MUSE_PROFILE_DEFAULTS.items():
        profile = profiles.get(name)
        if profile is None:
            profiles[name] = copy.deepcopy(defaults.get(name, fallback))
            continue
        if not isinstance(profile, dict):
            raise PreflightError(f'Invalid routing entry: muse profile {name} must be an object.')
        extra = sorted(set(profile) - {'model', 'effort'})
        if extra:
            raise PreflightError(f'Invalid routing entry: muse profile {name} may only set model/effort; got {extra}.')
        if 'model' in profile and (not isinstance(profile['model'], str) or not profile['model'].strip()):
            raise PreflightError(f'Invalid routing entry: muse profile {name} model must be a nonempty string.')
        if 'effort' in profile and profile['effort'] not in MUSE_EFFORTS:
            raise PreflightError(f'Invalid routing entry: muse profile {name} effort is unsupported: {profile["effort"]!r}.')
        for key, value in defaults.get(name, fallback).items():
            profile.setdefault(key, copy.deepcopy(value))


def load_routing_example(source, overlay=None):
    """Package routing defaults; a host overlay replaces whole top-level keys."""
    data = {}
    for name in (ROUTING_EXAMPLE, overlay):
        if name is None:
            continue
        path = source / name
        try:
            layer = json.loads(path.read_text(encoding='utf-8-sig'))
        except (ValueError, UnicodeError, OSError) as exc:
            raise PreflightError(f'Invalid source routing file {path}: {exc}. Repair it or use --refresh-routing to restore package defaults.') from exc
        if not isinstance(layer, dict):
            raise PreflightError(f'Source routing file {path} must contain a JSON object.')
        data.update(layer)
    if not isinstance(data.get('providers'), dict):
        raise PreflightError(f'Source routing file {source / ROUTING_EXAMPLE} must contain a providers object.')
    return data


def resolve_routing(source, root, gemini_override=None, claude_override=None, refresh_routing=False, muse_override=None,
                    routing_overlay=None):
    target = root / 'agent-framework/routing.json'
    preserving = target.exists() and not refresh_routing
    example = load_routing_example(source, routing_overlay)
    if preserving:
        try:
            config = json.loads(target.read_text(encoding='utf-8-sig'))
        except (ValueError, UnicodeError) as exc:
            raise PreflightError(f'Invalid routing file {target}: {exc}. Repair it or use --refresh-routing to restore package defaults.') from exc
    else:
        config = copy.deepcopy(example)
    if not isinstance(config, dict) or not isinstance(config.get('providers'), dict):
        raise PreflightError('Routing configuration must contain a providers object.')

    source_defaults = example['providers'] if preserving else {}

    target_version = config.get('version', 1) if preserving else ROUTING_VERSION
    if isinstance(target_version, bool) or not isinstance(target_version, int):
        raise PreflightError('Routing configuration version must be an integer.')

    providers_info = [
        ('gemini', 'agy', gemini_override),
        ('claude', 'claude', claude_override),
        ('muse', 'muse', muse_override),
        ('openai', 'codex', None),
        ('inception', 'python', None)
    ]
    for provider, command, override in providers_info:
        entry = config['providers'].get(provider)
        if entry is None and preserving:
            default_entry = source_defaults.get(provider, {
                'executable': command,
                'model': {'gemini': GEMINI_IMPLEMENT_MODEL, 'claude': 'claude-opus-5-6', 'muse': 'muse-wonder-1.0', 'openai': 'gpt-6.3-astra', 'inception': 'mercury-3'}[provider]
            })
            entry = copy.deepcopy(default_entry)
            if provider == 'muse':
                # Billing and priority are choices for the saved file's owner.
                for key in ('auth_mode', 'last_resort'):
                    entry.pop(key, None)
            config['providers'][provider] = entry
            if override is None:
                discovered = shutil.which(command)
                entry['executable'] = os.path.abspath(discovered) if discovered else command
                if not discovered:
                    print(f'Warning: {command} not found on PATH; retaining command name.')

        if entry is None:
            continue

        if preserving and provider == 'muse' and isinstance(entry, dict):
            for key, value in source_defaults.get('muse', {}).items():
                # Never move a saved stored login to pay-as-you-go billing, or
                # change when an existing setup reaches Muse.
                if key not in ('profiles', 'auth_mode', 'last_resort'):
                    entry.setdefault(key, copy.deepcopy(value))
            merge_muse_profiles(entry, source_defaults)
        if preserving and provider == 'gemini' and isinstance(entry, dict):
            entry.setdefault('reader_agent', 'framework-reader')
        if preserving and provider == 'openai' and isinstance(entry, dict):
            entry.setdefault('windows_sandbox', source_defaults.get('openai', {}).get('windows_sandbox', 'mxc'))
            entry.setdefault('orchestration_windows_sandbox',
                             source_defaults.get('openai', {}).get('orchestration_windows_sandbox', entry['windows_sandbox']))
            entry.setdefault('orchestration_writable_roots',
                             copy.deepcopy(source_defaults.get('openai', {}).get('orchestration_writable_roots', [])))
        if preserving and provider == 'inception' and isinstance(entry, dict):
            for key, value in source_defaults.get('inception', {}).items():
                entry.setdefault(key, copy.deepcopy(value))
        if provider == 'inception' and isinstance(entry, dict):
            entry.pop('api_key', None)
            entry.pop('INCEPTION_API_KEY', None)

        if not isinstance(entry, dict) or not entry.get('model') or not entry.get('executable'):
            raise PreflightError(f'Invalid routing entry: {provider}')
        if provider == 'openai' and entry.get('windows_sandbox') not in ('mxc', 'elevated', 'unelevated'):
            raise PreflightError('Invalid routing entry: openai windows_sandbox must be mxc, elevated, or unelevated.')
        if provider == 'openai' and entry.get('orchestration_windows_sandbox') not in ('mxc', 'elevated', 'unelevated'):
            raise PreflightError('Invalid routing entry: openai orchestration_windows_sandbox must be mxc, elevated, or unelevated.')
        if provider == 'openai' and (not isinstance(entry.get('orchestration_writable_roots', []), list) or
                                     not all(isinstance(path, str) and path.strip()
                                             for path in entry.get('orchestration_writable_roots', []))):
            raise PreflightError('Invalid routing entry: openai orchestration_writable_roots must be paths.')
        if override is not None:
            if not override.strip():
                raise PreflightError(f'Empty executable override: {provider}')
            entry['executable'] = override
            if not shutil.which(override):
                print(f'Warning: executable override {override!r} is not available; check its path before use.')
        elif not preserving:
            discovered = shutil.which(command)
            # Keep stable launcher paths (including Homebrew symlinks) across upgrades.
            entry['executable'] = os.path.abspath(discovered) if discovered else command
            if not discovered:
                print(f'Warning: {command} not found on PATH; retaining command name.')
    gemini_entry = config['providers'].get('gemini')
    if isinstance(gemini_entry, dict):
        reader_path = str(Path.home().resolve() / '.gemini/config/agents/framework-reader.md')
        previous_default = str(root.parent / '.gemini/config/agents/framework-reader.md')
        if gemini_entry.get('reader_agent_file') in (None, '~/.gemini/config/agents/framework-reader.md', previous_default):
            gemini_entry['reader_agent_file'] = reader_path

    if preserving:
        # Stream telemetry is universal in v7. Make the effective default
        # visible in preserved routing files while retaining every explicit
        # operator value, including zero (disabled).
        for provider_name in ('gemini', 'claude', 'muse', 'inception'):
            entry = config['providers'].get(provider_name)
            provider_defaults = source_defaults.get(provider_name, {})
            if (isinstance(entry, dict) and 'heartbeat_seconds' not in entry and
                    'heartbeat_seconds' in provider_defaults):
                entry['heartbeat_seconds'] = provider_defaults['heartbeat_seconds']
        gemini = config['providers'].get('gemini')
        defaults = source_defaults.get('gemini', {})
        # v6 separated Gemini's provider soft timeout from the historical
        # global 900-second default.  Only fill missing fields in that legacy
        # shape; explicitly configured values remain authoritative.
        if target_version < 6 and isinstance(gemini, dict) and config.get('timeout_seconds') == 900:
            for key in ('timeout_seconds', 'termination_grace_seconds', 'heartbeat_seconds'):
                if key in defaults and key not in gemini:
                    gemini[key] = defaults[key]
        # v7 moves the packaged Gemini timeout away from the observed
        # 30-minute cliff.  The exact v6 default migrates; every other value is
        # treated as an operator override and preserved.
        elif target_version == 6 and isinstance(gemini, dict) and gemini.get('timeout_seconds') == 1800:
            gemini['timeout_seconds'] = defaults.get('timeout_seconds', 3600)
        # v8 upgrades only the old packaged review pin. Preserve operator
        # overrides and make this one-time, including on repeated installs.
        claude = config['providers'].get('claude')
        if (target_version < 8 and isinstance(claude, dict) and
                claude.get('model') == 'claude-opus-5'):
            claude['model'] = 'claude-opus-5-5'
        if target_version < 20 and isinstance(claude, dict):
            upgrade_direct_claude_model(claude)
        openai = config['providers'].get('openai')
        if target_version < 20 and isinstance(openai, dict) and openai.get('model') == 'gpt-6.1-sol':
            openai['model'] = 'gpt-6.3-astra'
        # v9 retires DeepSeek from active routing and defaults.
        # Pre-v9 upgrades remove the legacy providers.deepseek entry
        # while preserving other custom provider settings or state.
        if target_version < 9:
            retired = config['providers'].pop('deepseek', None)
            env_name = retired.get('api_key_env') if isinstance(retired, dict) else None
            if isinstance(env_name, str) and env_name and env_name != 'DEEPSEEK_API_KEY':
                # Retain only the credential name needed for subprocess/log
                # filtering, never a provider route or the credential value.
                names = config.setdefault('retired_secret_env_vars', [])
                if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                    raise PreflightError('retired_secret_env_vars must be a list of environment variable names.')
                if env_name not in names:
                    names.append(env_name)
    config['version'] = max(target_version, ROUTING_VERSION)
    # v12 adds editable activity chains. Retain explicit operator choices and
    # carry forward legacy provider pin customizations into the routine profile.
    default_profiles = example.get('profiles', {})
    default_activities = example.get('activities', {})
    if not isinstance(default_profiles, dict) or not isinstance(default_activities, dict):
        raise PreflightError('Source routing profiles and activities must be objects.')
    profiles = config.setdefault('profiles', {})
    activities = config.setdefault('activities', {})
    if not isinstance(profiles, dict) or not isinstance(activities, dict):
        raise PreflightError('Routing profiles and activities must be objects.')
    # Upgrade packaged direct Claude pins before comparing saved profiles with
    # the current defaults, so stock profiles are not mistaken for custom ones.
    if preserving and target_version < 20:
        for name in DIRECT_CLAUDE_PROFILES:
            profile = profiles.get(name)
            if isinstance(profile, dict) and profile.get('provider') == 'claude':
                upgrade_direct_claude_model(profile)
        astra = profiles.get('openai-astra')
        if isinstance(astra, dict) and astra.get('provider') == 'openai' and astra.get('model') == 'gpt-6-astra':
            astra['model'] = 'gpt-6.3-astra'
    # Normalize the legacy pin before using it to infer a missing activity or
    # carrying an older provider selection forward into the profile registry.
    if preserving and target_version < 19:
        gemini = config['providers']['gemini']
        if retired_antigravity_model(gemini.get('model')):
            gemini['model'] = GEMINI_IMPLEMENT_MODEL
    if preserving and target_version < 12:
        mappings = {'gemini': 'gemini-flash', 'claude': 'claude-opus', 'muse': 'muse-wonder', 'openai': 'openai-sol'}
        for provider, profile_name in mappings.items():
            entry = config['providers'].get(provider, {})
            if isinstance(entry, dict) and profile_name not in profiles:
                if provider == 'gemini' and entry['model'] == GEMINI_IMPLEMENT_MODEL:
                    continue
                source_entry = source_defaults.get(provider, {})
                reference = RETIRED_GEMINI_PROFILES['gemini-flash'] if provider == 'gemini' else {**default_profiles, **RETIRED_OPENAI_PROFILES}[profile_name]
                profile = copy.deepcopy(reference)
                if provider == 'gemini' or entry.get('model') != source_entry.get('model'):
                    profile['model'] = entry['model']
                if entry.get('effort', 'medium') != source_entry.get('effort', 'medium'):
                    profile['effort'] = entry['effort']
                profiles[profile_name] = profile
        muse_profiles = config['providers'].get('muse', {}).get('profiles', {})
        for old, new in (('complex', 'muse-full'), ('escalation', 'muse-full-high')):
            if new not in profiles and old in muse_profiles:
                profiles[new] = {'provider': 'muse', **copy.deepcopy(muse_profiles[old])}
    if preserving:
        migrate_activity_defaults(config, example, target_version, claude_host=routing_overlay is not None)
        rename_openai_routes(config, default_profiles, target_version)
    # From v19 a missing unused default can be a profile we retired on upgrade.
    # Keep it absent on reinstall, while still filling a referenced stock key.
    referenced = {profile for chain in activities.values() if isinstance(chain, list)
                  for profile in chain if isinstance(profile, str)}
    for name, value in default_profiles.items():
        if not preserving or not 19 <= target_version <= ROUTING_VERSION or name in referenced:
            profiles.setdefault(name, copy.deepcopy(value))
    if not preserving:
        for name, value in default_activities.items():
            activities.setdefault(name, copy.deepcopy(value))
    try:
        if preserving:
            # A saved registry can mask a malformed packaged entry on reinstall.
            validate_activity_registry({**example, 'profiles': default_profiles, 'activities': default_activities})
        if preserving and target_version < 19:
            retire_gemini_routes(config)
        validate_activity_registry(config)
    except ValueError as exc:
        raise PreflightError(str(exc)) from exc
    # Merge capability defaults without overwriting saved operator choices.
    defaults = example
    capabilities = config.setdefault('capabilities', {})
    if not isinstance(capabilities, dict):
        raise PreflightError('Routing capabilities must be an object.')
    jev_defaults = defaults.get('capabilities', {}).get('jev', {})
    jev = capabilities.setdefault('jev', {})
    if not isinstance(jev, dict):
        raise PreflightError('Routing capabilities.jev must be an object.')
    if preserving and 'allowed_roots' in jev and 'authorization_mode' not in jev:
        jev['authorization_mode'] = 'allowed_roots'
    for key, value in jev_defaults.items():
        jev.setdefault(key, value)
    if not isinstance(jev.get('enabled'), bool):
        raise PreflightError('Routing capabilities.jev.enabled must be a boolean.')
    if jev.get('authorization_mode') not in ('all_workspaces', 'allowed_roots'):
        raise PreflightError('Routing capabilities.jev.authorization_mode must be all_workspaces or allowed_roots.')
    # Workflow settings define execution gates. Merge missing defaults on upgrade
    # while preserving explicit operator choices and unrelated settings.
    workflow_defaults = defaults.get('workflow', {})
    if not isinstance(workflow_defaults, dict):
        raise PreflightError('Source routing workflow must be an object.')
    workflow = config.setdefault('workflow', {})
    if not isinstance(workflow, dict):
        raise PreflightError('Routing workflow must be an object.')
    for key, value in workflow_defaults.items():
        workflow.setdefault(key, value)
    for key, value in workflow.items():
        if key == 'require_jev_evidence' and not isinstance(value, bool):
            raise PreflightError('Routing workflow.require_jev_evidence must be a boolean.')
    return config


def manifest_hashes(root):
    """Installed path to SHA-256 recorded by the previous install manifest under root."""
    try:
        manifest = json.loads((root / MANIFEST).read_text(encoding='utf-8'))
        return {Path(entry['path']).resolve(): entry['sha256'].upper() for entry in manifest['files']}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def owned(hashes, target, existing):
    """True when a manifest recorded exactly these bytes for target."""
    return hashes.get(target.resolve()) == hashlib.sha256(existing).hexdigest().upper()


def host_root(settings, override=None):
    return Path(override or os.environ.get(settings['env']) or Path.home() / settings['default_dir']).expanduser().absolute()


def reader_owner_roots(root):
    """Install roots whose manifests may own the shared Gemini reader helper."""
    return list(dict.fromkeys([root, *(host_root(settings).resolve() for settings in HOSTS.values())]))


def replace_lines(text, replacements, label):
    """Swap exact whole lines; a missing or ambiguous line means the source drifted."""
    lines = text.split('\n')
    for item in replacements:
        matches = [i for i, line in enumerate(lines) if line == item['old']]
        if len(matches) != 1:
            raise PreflightError(f'{label}: a derived replacement no longer matches exactly one source line '
                                 f'({len(matches)} matches): {item["old"][:80]!r}')
        lines[matches[0]] = item['new']
    return '\n'.join(lines)


def derived_files(source, root, spec_name):
    """Host files rendered from Codex roles and skills plus exact line replacements."""
    import tomllib  # Python 3.11+, checked before planning.
    try:
        spec = tomllib.loads((source / spec_name).read_text(encoding='utf-8'))
        files = []
        for role, agent in spec['agents'].items():
            data = tomllib.loads((source / f'agents/{role}.toml').read_text(encoding='utf-8'))
            body = replace_lines(data['developer_instructions'].strip(), agent.get('replace', []), f'agents/{role}.toml')
            files.append((root / 'agents' / f'{role}.md',
                          f"---\nname: {role}\ndescription: {agent.get('description', data['description'])}\n"
                          f"tools: {agent['tools']}\nmodel: {agent['model']}\n---\n\n{body}\n"))
        for name, skill in spec['skills'].items():
            text = (source / skill['source']).read_text(encoding='utf-8-sig')
            files.append((root / 'skills' / name / 'SKILL.md', replace_lines(text, skill['replace'], skill['source'])))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PreflightError(f'Invalid derived host files {source / spec_name}: {exc!r}') from exc
    return files


def host_target(host, root, name):
    """Map a source path to its installed location for the selected host."""
    if host == 'claude':
        if name.startswith('claude/skills/'):
            return root / name[len('claude/'):]
        if name.startswith('skills/') and name.split('/')[1] in SHARED_SKILLS:
            return root / name
        # Codex roles and skills ship inside the package for reference only.
        return root / 'agent-framework' / name
    return root / (name if name.startswith('skills/') or
                   (name.startswith('agents/') and name.endswith('.toml')) else 'agent-framework/' + name)


def build_plan(source, root, gemini_override=None, claude_override=None, refresh_routing=False, muse_override=None,
               host='codex'):
    settings = HOSTS[host]
    entries = [(name, host_target(host, root, name), (source / name).read_bytes())
               for name in collect_sources(source, host)]
    if settings['derived']:
        entries += [(settings['derived'], target, content.encode('utf-8'))
                    for target, content in derived_files(source, root, settings['derived'])]
    plan = {}
    hashes = manifest_hashes(root)
    for name, target, content in entries:
        check_path(target)
        if name == settings['policy'] or target.is_relative_to(root / 'skills'):
            # Shared skills are written for the Codex layout; both hosts install
            # the framework itself under <root>/agent-framework.
            text = content.decode('utf-8-sig')
            for placeholder in ROOT_PLACEHOLDERS:
                text = text.replace(placeholder, root.as_posix())
            content = text.encode('utf-8')
        plan[target] = content
        # Replace only files this installer wrote before, never an unowned
        # name collision with a user's own agent or skill.
        if (settings['protect_user_files'] and
                (target.is_relative_to(root / 'agents') or target.is_relative_to(root / 'skills'))
                and target.exists()):
            existing = target.read_bytes()
            if existing != content and not owned(hashes, target, existing):
                raise PreflightError(f'Existing file differs and is not owned by this framework: {target}. '
                                     'Rename or remove it, then rerun the installer.')
    agents = root / settings['instructions']
    routing = root / 'agent-framework/routing.json'
    check_path(agents)
    check_path(routing)
    policy_target = host_target(host, root, settings['policy'])
    policy = plan[policy_target].decode('utf-8')
    plan[agents] = generate_agents_content(agents, policy, settings['markers']).encode('utf-8')
    data = resolve_routing(
        source=source,
        root=root,
        gemini_override=gemini_override,
        claude_override=claude_override,
        muse_override=muse_override,
        refresh_routing=refresh_routing,
        routing_overlay=settings['routing_overlay'],
    )
    plan[routing] = (json.dumps(data, indent=2) + '\n').encode('utf-8')
    # Antigravity discovers reader agents in its own global config directory.
    # Upgrade only a definition whose bytes still match our previous manifest;
    # an operator edit or unowned collision must remain untouched.
    reader = Path.home().resolve() / '.gemini/config/agents/framework-reader.md'
    check_path(reader)
    content = (source / 'agents/framework-reader.md').read_bytes()
    if reader.exists():
        existing = reader.read_bytes()
        # Both hosts share this file, so either host's manifest proves ownership.
        if existing != content and not any(owned(hashes if owner == root else manifest_hashes(owner), reader, existing)
                                           for owner in reader_owner_roots(root)):
            raise PreflightError(f'Existing Gemini reader agent differs: {reader}')
    plan[reader] = content
    return plan


def install_framework(codex_home=None, dry_run=False, gemini_override=None,
                      claude_override=None, refresh_routing=False, source=None, muse_override=None,
                      host='codex', claude_home=None):
    if sys.version_info < (3, 11):
        raise PreflightError('Python 3.11 or newer is required.')
    if host not in HOSTS:
        raise PreflightError(f'Unknown host: {host!r}; expected codex or claude.')
    settings = HOSTS[host]
    homes = {'codex': codex_home, 'claude': claude_home}
    for other, value in homes.items():
        if other != host and value:
            raise PreflightError(f'--{other}-home does not apply to the {host} host.')
    source_root = Path(source or Path(__file__).absolute().parent).expanduser().absolute()
    root = host_root(settings, homes[host])
    check_path(source_root, directory=True)
    check_path(root, directory=True)
    source_root, root = source_root.resolve(), root.resolve()
    if root == root.parent:
        raise PreflightError(f"Refusing a filesystem root as the {settings['label']} directory.")
    if source_root.is_relative_to(root) or root.is_relative_to(source_root):
        raise PreflightError('Source package and destination must not overlap. Run the installer from a separate source clone or release ZIP, not the installed copy.')
    manifest_path = root / MANIFEST
    backup_base = root / 'agent-framework/backups'
    lock_path = root / '.agent-framework-install.lock'
    check_path(manifest_path)
    check_path(backup_base, directory=True)
    check_path(lock_path)
    if lock_path.exists():
        raise InstallLockError(f'Existing installer lock: {lock_path}. Investigate before removing it.')
    plan = build_plan(
        source=source_root,
        root=root,
        gemini_override=gemini_override,
        claude_override=claude_override,
        muse_override=muse_override,
        refresh_routing=refresh_routing,
        host=host,
    )
    if dry_run:
        print('Dry run requested. No changes made.')
        print(f"Target {settings['label']} root: {root}")
        for target in plan:
            print(f'  {target}')
        return

    root.mkdir(parents=True, exist_ok=True)
    try:
        lock = lock_path.open('x', encoding='utf-8')
    except FileExistsError as exc:
        raise InstallLockError(f'Existing installer lock: {lock_path}') from exc
    backup_dir = backup_base / (dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex)
    try:
        with lock:
            lock.write(f'pid={os.getpid()}\n')
        # Re-read mutable installed settings after acquiring the installer lock.
        check_path(manifest_path)
        check_path(backup_base, directory=True)
        plan = build_plan(
            source=source_root,
            root=root,
            gemini_override=gemini_override,
            claude_override=claude_override,
            muse_override=muse_override,
            refresh_routing=refresh_routing,
            host=host,
        )
        backup_dir.mkdir(parents=True, exist_ok=False)
        backups = {}
        for target in [*plan, manifest_path]:
            if target.exists():
                backup = backup_dir / (target.relative_to(root) if target.is_relative_to(root)
                                       else Path('external-gemini-reader.md'))
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
                backups[target] = str(backup)
        entries = []
        for target, content in plan.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            entries.append({'path': str(target), 'backup': backups.get(target),
                            'sha256': hashlib.sha256(content).hexdigest().upper()})
        manifest = {'version': 5, 'installed_at': dt.datetime.now(dt.timezone.utc).isoformat(),
                    'backup_directory': str(backup_dir), 'files': entries}
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    except BaseException:
        print(f'Installation did not complete. Partial changes may exist; no automatic rollback. Backups: {backup_dir}', file=sys.stderr)
        raise
    finally:
        lock_path.unlink()
    print(f'Framework installed successfully into {root}')
    print(f'Backups stored in: {backup_dir}')
    print(settings['restart'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', choices=sorted(HOSTS), default='codex',
                        help='Agent host to install for: codex (~/.codex, AGENTS.md) or claude (~/.claude, CLAUDE.md).')
    parser.add_argument('--codex-home', help='Override CODEX_HOME or ~/.codex (codex host).')
    parser.add_argument('--claude-home', help='Override CLAUDE_CONFIG_DIR or ~/.claude (claude host).')
    parser.add_argument('--dry-run', action='store_true', help='Validate and list destinations without writes.')
    parser.add_argument('--gemini', help='Override Gemini executable.')
    parser.add_argument('--claude', help='Override Claude executable.')
    parser.add_argument('--muse', help='Override Muse executable.')
    parser.add_argument('--refresh-routing', action='store_true', help='Reset routing to package defaults and rediscover CLIs.')
    parser.add_argument('--source', help='Use another complete source package.')
    args = parser.parse_args(argv)
    try:
        install_framework(
            codex_home=args.codex_home,
            dry_run=args.dry_run,
            gemini_override=args.gemini,
            claude_override=args.claude,
            muse_override=args.muse,
            refresh_routing=args.refresh_routing,
            source=args.source,
            host=args.host,
            claude_home=args.claude_home,
        )
    except (InstallError, OSError, ValueError) as exc:
        print(f'Installation error: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
