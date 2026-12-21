#!/usr/bin/env python3
"""Comprehensive test suite for the Codex agent framework installer."""

import uuid
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
import unittest
from unittest import mock

# Ensure install.py from repository root is importable
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from install import (
    InstallLockError,
    PreflightError,
    install_framework,
    resolve_routing,
    BEGIN_MARKER,
    END_MARKER,
    V12_ACTIVITY_DEFAULTS,
    V13_ACTIVITY_DEFAULTS,
    V15_ACTIVITY_DEFAULTS,
    V16_ACTIVITY_DEFAULTS,
    V17_ACTIVITY_DEFAULTS,
    V18_ACTIVITY_DEFAULTS,
    CLAUDE_V15_ACTIVITY_DEFAULTS,
    CLAUDE_V16_ACTIVITY_DEFAULTS,
    CLAUDE_V17_ACTIVITY_DEFAULTS,
    CLAUDE_V18_ACTIVITY_DEFAULTS,
    CLAUDE_PRE_HYDROGEN_DEFAULTS,
    OPENAI_V20_RENAMES,
    RETIRED_OPENAI_PROFILES,
)

SCRATCH_BASE = REPO_ROOT / ".llm-output" / "scratch_test_install"
SOURCE_FILES = ('install.py', 'GLOBAL_POLICY.md', 'README.md', 'routing.example.json', 'task-template.json')
SOURCE_DIRS = ('agents', 'skills', 'scripts', 'docs')
V18_GEMINI_MODELS = {
    'gemini-flash': ('gemini-3.8-flash-medium', 'medium'),
    'gemini-flash-high': ('gemini-3.8-flash-high', 'high'),
    'gemini-argon': ('gemini-4-argon-medium', 'medium'),
    'gemini-argon-high': ('gemini-4-argon-high', 'high'),
}


def historical_gemini(config):
    """Restore the provider pin and profile definitions shipped through v18."""
    config['providers']['gemini']['model'] = 'gemini-3.8-flash-medium'
    config['profiles'].update({
        name: {'provider': 'gemini', 'model': model, 'effort': effort}
        for name, (model, effort) in V18_GEMINI_MODELS.items()
    })
    if config.get('version', 0) < 20 or config.get('version') == 99:
        historical_openai(config)


def historical_openai(config):
    """Restore the OpenAI pins and profile names shipped through v19."""
    config['providers']['openai']['model'] = 'gpt-6.1-sol'
    for name in ('openai-astra-medium', 'openai-astra-low'):
        config['profiles'].pop(name, None)
    config['profiles']['openai-astra'] = {'provider': 'openai', 'model': 'gpt-6-astra', 'effort': 'high'}
    config['profiles'].update(json.loads(json.dumps(RETIRED_OPENAI_PROFILES)))


def renamed(chain):
    """Expected v20 names for untouched OpenAI routes."""
    return list(dict.fromkeys(OPENAI_V20_RENAMES.get(name, name) for name in chain))


def upgraded_profiles(profiles):
    """Expected profile registry after untouched OpenAI routes move to v20."""
    current = json.loads((REPO_ROOT / 'routing.example.json').read_text(encoding='utf-8'))['profiles']
    kept = {name: profile for name, profile in profiles.items() if name not in OPENAI_V20_RENAMES}
    return {**kept, **{name: current[name] for name in OPENAI_V20_RENAMES.values()}}


def without_retired(chain):
    """Expected surviving order for a historical stock chain."""
    return renamed([name for name in chain if name not in V18_GEMINI_MODELS])


def copy_source_package(dest, extra_dirs=()):
    """Copy the installable package (not caches or scratch output) into dest."""
    dest.mkdir()
    for name in SOURCE_FILES:
        shutil.copy2(REPO_ROOT / name, dest / name)
    for name in (*SOURCE_DIRS, *extra_dirs):
        shutil.copytree(REPO_ROOT / name, dest / name, ignore=shutil.ignore_patterns('__pycache__'))


class TestInstallFramework(unittest.TestCase):
    """Test suite covering all installer contracts and acceptance criteria."""

    def setUp(self):
        """Prepare retained scratch directory under repo .llm-output."""
        SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
        self.test_dir = SCRATCH_BASE / uuid.uuid4().hex[:12]
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self.fake_home = (self.test_dir / 'user_home').resolve()
        self.fake_home.mkdir()
        home_patch = mock.patch.object(Path, 'home', return_value=self.fake_home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.dest_root = self.test_dir / "target_codex"
        self.source_root = self.test_dir / "source"
        copy_source_package(self.source_root)

    def test_v12_custom_profile_and_chain_preserved_and_bad_reference_rejected(self):
        install_framework(str(self.dest_root), source=str(self.source_root))
        path = self.dest_root / 'agent-framework/routing.json'
        config = json.loads(path.read_text())
        config['profiles']['openai-astra-medium']['model'] = 'operator-sol'
        config['activities']['planning'] = ['openai-astra-medium', 'gemini-hydrogen']
        path.write_text(json.dumps(config))
        install_framework(str(self.dest_root), source=str(self.source_root))
        persisted = json.loads(path.read_text())
        self.assertEqual(persisted['profiles']['openai-astra-medium']['model'], 'operator-sol')
        self.assertEqual(persisted['activities']['planning'], ['openai-astra-medium', 'gemini-hydrogen'])
        persisted['activities']['planning'] = ['absent-profile']
        path.write_text(json.dumps(persisted))
        before_bad = path.read_bytes()
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(path.read_bytes(), before_bad)

    def test_v13_exact_default_chains_migrate_and_preserve_quota_bytes(self):
        install_framework(str(self.dest_root), source=str(self.source_root))
        path = self.dest_root / 'agent-framework/routing.json'
        current = json.loads(path.read_text())
        old = json.loads(path.read_text())
        historical_gemini(old)
        old['version'] = 12
        old['activities'] = json.loads(json.dumps(V12_ACTIVITY_DEFAULTS))
        for name in ('agy-opus', 'agy-opus-high', 'agy-sonnet', 'agy-sonnet-high', 'gemini-argon', 'gemini-argon-high'):
            old['profiles'].pop(name)
        old['providers']['muse']['timeout_seconds'] = 1234
        old['workflow']['require_jev_evidence'] = False
        old['operator_setting'] = {'keep': True}
        path.write_text(json.dumps(old))
        state_dir = path.parent / 'state'
        state_dir.mkdir(parents=True, exist_ok=True)
        fixtures = {'gemini-quota.json': b'{"model":"gemini-3.8-flash-medium","retry_at":4070908800,"error":{"message":"Individual quota reached. Resets in 94h6m29s."}}\r\n',
                    'gemini-claude-quota.json': b'operator evidence; do not repair during install',
                    'claude-quota.json': b'{"retry_at":4070908800}'}
        for name, content in fixtures.items():
            (state_dir / name).write_bytes(content)
        install_framework(str(self.dest_root), source=str(self.source_root))
        upgraded = json.loads(path.read_text())
        self.assertEqual(upgraded['version'], 20)
        self.assertEqual(upgraded['activities'], current['activities'])
        self.assertEqual(upgraded['profiles'], current['profiles'])
        self.assertEqual(upgraded['providers']['muse']['timeout_seconds'], 1234)
        self.assertFalse(upgraded['workflow']['require_jev_evidence'])
        self.assertEqual(upgraded['operator_setting'], {'keep': True})
        for name, content in fixtures.items():
            self.assertEqual((state_dir / name).read_bytes(), content)
        before = path.read_bytes()
        install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(path.read_bytes(), before)

    def test_v13_migration_preserves_custom_chain_and_profiles(self):
        install_framework(str(self.dest_root), source=str(self.source_root))
        path = self.dest_root / 'agent-framework/routing.json'
        config = json.loads(path.read_text())
        historical_gemini(config)
        config['version'] = 12
        config['activities'] = json.loads(json.dumps(V12_ACTIVITY_DEFAULTS))
        # Unmodified chains that depend on a custom profile are also preserved.
        config['profiles']['claude-opus']['model'] = 'operator-opus'
        config['profiles']['gemini-argon']['enabled'] = False
        config['activities']['documentation'] = ['openai-luna', 'gemini-flash']
        config['activities']['independent_review'] = ['claude-opus', 'openai-sol']
        expected = json.loads(json.dumps(config))
        path.write_text(json.dumps(config))
        upgraded = resolve_routing(self.source_root, self.dest_root)
        for name, chain in expected['activities'].items():
            if name in ('documentation', 'independent_review') or 'claude-opus' in chain:
                self.assertEqual(upgraded['activities'][name], without_retired(chain))
        self.assertEqual(upgraded['profiles'], {name: profile for name, profile in expected['profiles'].items()
                                                if name not in V18_GEMINI_MODELS})
        self.assertEqual(upgraded['activities']['verification'],
                         json.loads((self.source_root / 'routing.example.json').read_text())['activities']['verification'])

    def test_unknown_activity_keys_fail_preflight_before_mutation(self):
        source_path = self.source_root / 'routing.example.json'
        source_config = json.loads(source_path.read_text())
        source_config['activities']['unsupported'] = ['openai-astra-medium']
        source_path.write_text(json.dumps(source_config))
        with self.assertRaisesRegex(PreflightError, 'Unknown activity chain: unsupported'):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertFalse(self.dest_root.exists())

        source_config['activities'].pop('unsupported')
        source_path.write_text(json.dumps(source_config))
        install_framework(str(self.dest_root), source=str(self.source_root))
        framework = self.dest_root / 'agent-framework'
        routing_path = framework / 'routing.json'
        manifest_path = framework / 'install-manifest.json'
        sentinel = framework / 'README.md'
        saved = json.loads(routing_path.read_text())
        saved['activities']['unsupported'] = ['openai-astra-medium']
        routing_path.write_text(json.dumps(saved))
        before = (routing_path.read_bytes(), manifest_path.read_bytes(), sentinel.read_bytes())
        with self.assertRaisesRegex(PreflightError, 'Unknown activity chain: unsupported'):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual((routing_path.read_bytes(), manifest_path.read_bytes(), sentinel.read_bytes()), before)

        saved['activities'].pop('unsupported')
        saved['activities']['planning'] = ['gemini-hydrogen', 'openai-astra-medium']
        routing_path.write_text(json.dumps(saved))
        install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(json.loads(routing_path.read_text())['activities']['planning'],
                         ['gemini-hydrogen', 'openai-astra-medium'])
        stable = routing_path.read_bytes()
        source_config['activities']['unsupported'] = ['openai-astra-medium']
        source_path.write_text(json.dumps(source_config))
        with self.assertRaisesRegex(PreflightError, 'Unknown activity chain: unsupported'):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(routing_path.read_bytes(), stable)
        source_config['activities'].pop('unsupported')
        source_path.write_text(json.dumps(source_config))
        for bad_chain in ([], ['openai-astra-medium', 'openai-astra-medium'], ['absent-profile']):
            with self.subTest(chain=bad_chain):
                saved['activities']['planning'] = bad_chain
                routing_path.write_text(json.dumps(saved))
                before_bad = routing_path.read_bytes()
                message = ('references unknown or disabled profile' if bad_chain == ['absent-profile']
                           else 'Activity planning requires a nonempty chain')
                with self.assertRaisesRegex(PreflightError, message):
                    install_framework(str(self.dest_root), source=str(self.source_root))
                self.assertEqual(routing_path.read_bytes(), before_bad)

    def test_registry_validation_matches_dispatcher_for_source_and_saved_config(self):
        from scripts import provider_runner as runner

        source_path = self.source_root / 'routing.example.json'
        source_base = json.loads(source_path.read_text())

        def malformed(config, case):
            if case == 'empty_profile_name':
                config['profiles'][''] = dict(config['profiles']['openai-astra-medium'])
            elif case == 'blank_profile_name':
                config['profiles'][' '] = dict(config['profiles']['openai-astra-medium'])
            elif case == 'unknown_activity':
                config['activities']['unsupported'] = ['openai-astra-medium']
            elif case == 'empty_chain':
                config['activities']['planning'] = []
            elif case == 'duplicate_chain':
                config['activities']['planning'] = ['openai-astra-medium', 'openai-astra-medium']
            elif case == 'unknown_reference':
                config['activities']['planning'] = ['absent-profile']
            elif case == 'disabled_reference':
                config['profiles']['openai-astra-medium']['enabled'] = False
                config['activities']['planning'] = ['openai-astra-medium']
            elif case == 'unhashable_chain_item':
                config['activities']['planning'] = [['openai-astra-medium']]
            elif case == 'invalid_profile_field':
                config['profiles']['openai-astra-medium']['unexpected'] = True
            elif case == 'unhashable_effort':
                config['profiles']['openai-astra-medium']['effort'] = ['medium']

        cases = ('empty_profile_name', 'blank_profile_name', 'unknown_activity', 'empty_chain', 'duplicate_chain',
                 'unknown_reference', 'disabled_reference', 'unhashable_chain_item',
                 'invalid_profile_field', 'unhashable_effort')
        for case in cases:
            with self.subTest(source=case):
                candidate = json.loads(json.dumps(source_base))
                malformed(candidate, case)
                with self.assertRaises(ValueError):
                    runner.activity_routes(candidate, 'planning')
                source_path.write_text(json.dumps(candidate))
                with self.assertRaises(PreflightError):
                    install_framework(str(self.dest_root), source=str(self.source_root))
                self.assertFalse(self.dest_root.exists())

        for field in ('profiles', 'activities'):
            with self.subTest(source_shape=field):
                candidate = json.loads(json.dumps(source_base))
                candidate[field] = []
                with self.assertRaises(ValueError):
                    runner.activity_routes(candidate, 'planning')
                source_path.write_text(json.dumps(candidate))
                with self.assertRaises(PreflightError):
                    install_framework(str(self.dest_root), source=str(self.source_root))
                self.assertFalse(self.dest_root.exists())

        source_base['profiles']['operator-extra'] = {'provider': 'openai', 'model': 'operator-model',
                                                      'effort': 'medium'}
        source_base['activities']['planning'] = ['operator-extra', 'gemini-hydrogen', 'openai-astra-medium']
        self.assertEqual(runner.activity_routes(source_base, 'planning'),
                         ['operator-extra', 'gemini-hydrogen', 'openai-astra-medium'])
        source_path.write_text(json.dumps(source_base))
        install_framework(str(self.dest_root), source=str(self.source_root))
        framework = self.dest_root / 'agent-framework'
        routing_path = framework / 'routing.json'
        saved_base = json.loads(routing_path.read_text())
        self.assertEqual(runner.activity_routes(saved_base, 'planning'),
                         ['operator-extra', 'gemini-hydrogen', 'openai-astra-medium'])
        manifest = (framework / 'install-manifest.json').read_bytes()
        readme = (framework / 'README.md').read_bytes()
        for case in cases:
            with self.subTest(saved=case):
                candidate = json.loads(json.dumps(saved_base))
                malformed(candidate, case)
                with self.assertRaises(ValueError):
                    runner.activity_routes(candidate, 'planning')
                routing_path.write_text(json.dumps(candidate))
                invalid_bytes = routing_path.read_bytes()
                with self.assertRaises(PreflightError):
                    install_framework(str(self.dest_root), source=str(self.source_root))
                self.assertEqual(routing_path.read_bytes(), invalid_bytes)
                self.assertEqual((framework / 'install-manifest.json').read_bytes(), manifest)
                self.assertEqual((framework / 'README.md').read_bytes(), readme)

    def test_v12_reader_collision_and_missing_source_fail_preflight(self):
        helper = self.fake_home / '.gemini/config/agents/framework-reader.md'
        helper.parent.mkdir(parents=True)
        helper.write_text('unrelated custom agent')
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertFalse((self.dest_root / 'agent-framework/routing.json').exists())
        helper.unlink()
        (self.source_root / 'scripts/test_activity_dispatch.py').unlink()
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertFalse((self.dest_root / 'agent-framework/routing.json').exists())

    def test_reader_manifest_owned_upgrade_and_operator_edit_collision(self):
        install_framework(str(self.dest_root), source=str(self.source_root))
        helper = self.fake_home / '.gemini/config/agents/framework-reader.md'
        packaged = self.source_root / 'agents/framework-reader.md'
        packaged.write_bytes(packaged.read_bytes() + b'\n# packaged revision\n')
        config_path = self.dest_root / 'agent-framework/routing.json'
        config = json.loads(config_path.read_text())
        config['providers']['openai']['windows_sandbox'] = 'unelevated'
        config['providers']['openai']['orchestration_windows_sandbox'] = 'mxc'
        config_path.write_text(json.dumps(config))
        install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(helper.read_bytes(), packaged.read_bytes())
        self.assertEqual(json.loads(config_path.read_text())['providers']['openai']['windows_sandbox'],
                         'unelevated')
        self.assertEqual(json.loads(config_path.read_text())['providers']['openai']['orchestration_windows_sandbox'],
                         'mxc')
        manifest = json.loads((self.dest_root / 'agent-framework/install-manifest.json').read_text())
        entry = next(entry for entry in manifest['files'] if Path(entry['path']) == helper)
        self.assertTrue(Path(entry['backup']).is_file())
        helper.write_text('operator edit')
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(helper.read_text(), 'operator edit')

    def test_custom_codex_home_reader_uses_actual_home_for_flag_env_and_upgrade(self):
        from scripts import provider_runner as runner
        helper = self.fake_home / '.gemini/config/agents/framework-reader.md'
        custom_root = self.test_dir / 'nested with spaces' / 'profiles' / 'codex-home'
        install_framework(codex_home=str(custom_root), source=str(self.source_root))
        config_path = custom_root / 'agent-framework/routing.json'
        config = json.loads(config_path.read_text())
        self.assertEqual(config['providers']['gemini']['reader_agent_file'], str(helper))
        self.assertEqual(helper.read_bytes(), (self.source_root / 'agents/framework-reader.md').read_bytes())
        runner.validate_gemini_reader(config['providers']['gemini'], custom_root)
        self.assertFalse((custom_root.parent / '.gemini/config/agents/framework-reader.md').exists())
        custom_guide = custom_root / 'agent-framework/docs/FRAMEWORK.md'
        self.assertIn(f'[FRAMEWORK.md](<{custom_guide.resolve().as_posix()}>)',
                      (custom_root / 'skills/route-activity/SKILL.md').read_text())
        self.assertTrue(custom_guide.is_file())

        # An earlier v12 install could have saved the wrong generated path.
        config['providers']['gemini']['reader_agent_file'] = str(custom_root.parent / '.gemini/config/agents/framework-reader.md')
        config_path.write_text(json.dumps(config))
        install_framework(codex_home=str(custom_root), source=str(self.source_root))
        migrated = json.loads(config_path.read_text())
        self.assertEqual(migrated['providers']['gemini']['reader_agent_file'], str(helper))

        env_root = self.test_dir / 'another space' / 'nested' / 'codex-home'
        with mock.patch.dict(os.environ, {'CODEX_HOME': str(env_root)}):
            install_framework(source=str(self.source_root))
        env_config = json.loads((env_root / 'agent-framework/routing.json').read_text())
        self.assertEqual(env_config['providers']['gemini']['reader_agent_file'], str(helper))
        runner.validate_gemini_reader(env_config['providers']['gemini'], env_root)
        env_guide = env_root / 'agent-framework/docs/FRAMEWORK.md'
        self.assertIn(f'[FRAMEWORK.md](<{env_guide.resolve().as_posix()}>)',
                      (env_root / 'skills/route-activity/SKILL.md').read_text())
        self.assertTrue(env_guide.is_file())

    def test_fresh_install(self):
        """Exercise fresh install into clean target codex root."""
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
        )

        # Check framework files in agent-framework
        af_dir = self.dest_root / "agent-framework"
        self.assertTrue((af_dir / "install-manifest.json").exists())
        self.assertTrue((af_dir / "routing.json").exists())
        self.assertTrue((af_dir / "GLOBAL_POLICY.md").exists())
        self.assertTrue((af_dir / "task-template.json").exists())
        self.assertTrue((af_dir / "README.md").exists())
        self.assertTrue((af_dir / "routing.example.json").exists())
        self.assertTrue((af_dir / "install.py").exists())
        self.assertTrue((af_dir / "scripts" / "provider_runner.py").exists())
        for name in ('run_tests.py', 'test_run_tests.py'):
            self.assertEqual((af_dir / 'scripts' / name).read_bytes(),
                             (self.source_root / 'scripts' / name).read_bytes())
        self.assertEqual(
            (af_dir / "scripts" / "test_muse_provider.py").read_bytes(),
            (self.source_root / "scripts" / "test_muse_provider.py").read_bytes(),
        )
        for name in ('jev_client.py', 'jev_search.py', 'jev_review.py',
                     'mercury_provider.py', 'mercury_reader.py',
                     'test_mercury_provider.py', 'test_mercury_reader.py'):
            self.assertTrue((af_dir / 'scripts' / name).is_file())
            self.assertEqual((af_dir / 'scripts' / name).read_bytes(),
                             (self.source_root / 'scripts' / name).read_bytes())
        self.assertTrue((af_dir / "docs" / "FRAMEWORK.md").exists())
        self.assertTrue((af_dir / "scripts" / "test_activity_dispatch.py").exists())
        self.assertEqual((self.fake_home / '.gemini/config/agents/framework-reader.md').read_bytes(),
                         (self.source_root / 'agents/framework-reader.md').read_bytes())
        self.assertEqual(len(json.loads((af_dir / 'routing.json').read_text())['activities']), 16)

        # Check agents
        agents_dir = self.dest_root / "agents"
        self.assertTrue((agents_dir / "implementer.toml").exists())
        self.assertTrue((agents_dir / "reviewer.toml").exists())
        self.assertTrue((agents_dir / "structured-thinker.toml").exists())
        expected_roles = {
            "implementer": ("gpt-6.3-astra", "low"),
            "explorer": ("gpt-6.3-astra", "low"),
            "docs-researcher": ("gpt-6.3-astra", "low"),
            "refactor-auditor": ("gpt-6.3-astra", "low"),
            "verifier": ("gpt-6.3-astra", "low"),
            "complex-implementer": ("gpt-6.3-astra", "medium"),
            "planner": ("gpt-6.3-astra", "medium"),
            "test-engineer": ("gpt-6.3-astra", "medium"),
            "correctness-gate": ("gpt-6.3-astra", "high"),
            "security-reviewer": ("gpt-6.3-astra", "high"),
            "quality-gate-max": ("gpt-6.3-astra", "max"),
            "reviewer": ("gpt-6.3-astra", "medium"),
            "structured-thinker": ("gpt-6.3-astra", "medium"),
        }
        for role, expected in expected_roles.items():
            with self.subTest(role=role):
                data = tomllib.loads((agents_dir / (role + ".toml")).read_text(encoding="utf-8"))
                self.assertEqual((data["model"], data["model_reasoning_effort"]), expected)

        # Check skills
        skills_dir = self.dest_root / "skills"
        gemini_skill = skills_dir / "ask-gemini" / "SKILL.md"
        claude_skill = skills_dir / "ask-claude" / "SKILL.md"
        self.assertTrue(gemini_skill.exists())
        self.assertTrue(claude_skill.exists())
        muse_skill = skills_dir / "ask-muse" / "SKILL.md"
        self.assertTrue(muse_skill.exists())
        route_skill = skills_dir / 'route-activity/SKILL.md'
        self.assertTrue(route_skill.exists())
        guide = af_dir / 'docs/FRAMEWORK.md'
        self.assertIn(f'[FRAMEWORK.md](<{guide.resolve().as_posix()}>)', route_skill.read_text())
        self.assertTrue(guide.is_file())
        simplify = skills_dir / 'simplify/SKILL.md'
        self.assertTrue(simplify.exists())
        simplify_text = simplify.read_text(encoding='utf-8')
        self.assertNotIn('{{CODEX_ROOT}}', simplify_text)
        self.assertIn(self.dest_root.resolve().as_posix() + '/agent-framework/docs/FRAMEWORK.md', simplify_text)
        for name in ('jev-search', 'jev-review'):
            content = (skills_dir / name / 'SKILL.md').read_text(encoding='utf-8')
            self.assertNotIn('{{CODEX_ROOT}}', content)
            self.assertIn(self.dest_root.resolve().as_posix() + '/agent-framework/scripts/', content)

        # Check AGENTS.md
        agents_md = self.dest_root / "AGENTS.md"
        self.assertTrue(agents_md.exists())

        # Verify template substitution with POSIX path
        dest_posix = self.dest_root.resolve().as_posix()
        self.assertIn(dest_posix, muse_skill.read_text(encoding="utf-8"))
        policy_content = (af_dir / "GLOBAL_POLICY.md").read_text(encoding="utf-8")
        self.assertIn(dest_posix, policy_content)
        self.assertNotIn("{{CODEX_ROOT}}", policy_content)
        self.assertIn("gpt-6.3-astra", policy_content)
        self.assertIn("claude-opus-5-6", policy_content)
        self.assertNotIn("gpt-5.6-", policy_content)

        gemini_content = gemini_skill.read_text(encoding="utf-8")
        self.assertIn(dest_posix, gemini_content)
        self.assertNotIn("{{CODEX_ROOT}}", gemini_content)

        claude_content = claude_skill.read_text(encoding="utf-8")
        self.assertIn(dest_posix, claude_content)
        self.assertNotIn("{{CODEX_ROOT}}", claude_content)

        agents_content = agents_md.read_text(encoding="utf-8")
        self.assertIn(BEGIN_MARKER, agents_content)
        self.assertIn(END_MARKER, agents_content)
        self.assertIn(dest_posix, agents_content)

        # The installed policy is generated from this package, not a separate rule copy.
        expected_policy = (self.source_root / 'GLOBAL_POLICY.md').read_text(encoding='utf-8').replace(
            '{{CODEX_ROOT}}', dest_posix)
        self.assertEqual(policy_content, expected_policy)
        self.assertIn(expected_policy.strip(), agents_content)
        self.assertIn('Structured thinking protocol for qualifying questions', agents_content)
        source_task = json.loads((self.source_root / 'task-template.json').read_text(encoding='utf-8'))
        installed_task = json.loads((af_dir / 'task-template.json').read_text(encoding='utf-8'))
        self.assertEqual(installed_task, source_task)
        self.assertFalse(installed_task['coverage']['required'])
        self.assertEqual(installed_task['coverage']['items'][0]['status'], 'planned')

        # Check manifest contents
        manifest = json.loads((af_dir / "install-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("version"), 5)
        self.assertIn("installed_at", manifest)
        self.assertIsInstance(manifest.get("files"), list)
        self.assertGreater(len(manifest["files"]), 15)

        # In fresh install, backups should all be None
        for entry in manifest["files"]:
            self.assertIn("path", entry)
            self.assertIn("sha256", entry)
            self.assertTrue(entry["sha256"].isupper())
            self.assertIsNone(entry["backup"])

        # Check routing.json
        routing = json.loads((af_dir / "routing.json").read_text(encoding="utf-8"))
        self.assertEqual(routing.get("version"), 20)
        self.assertIn("providers", routing)
        self.assertIn("gemini", routing["providers"])
        self.assertNotIn("deepseek", routing["providers"])
        self.assertIn("claude", routing["providers"])
        self.assertEqual(routing["providers"]["muse"]["model"], "muse-wonder-1.0")
        self.assertEqual(routing["providers"]["gemini"]["timeout_seconds"], 3600)
        self.assertEqual(routing["providers"]["claude"]["model"], "claude-opus-5-6")
        self.assertEqual(routing["providers"]["claude"]["effort"], "medium")

        # Check lock released
        self.assertFalse((self.dest_root / ".agent-framework-install.lock").exists())

    def test_repeated_install_preserving_config_and_state(self):
        """Repeated install must preserve unrelated config, runtime state, and custom routing."""
        # 1. Initial install
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
        )

        # 2. Add unrelated configuration and runtime state
        unrelated_config = self.dest_root / "config.toml"
        unrelated_config.write_text('theme = "custom-dark"\nauth_mode = "manual"\n', encoding="utf-8")

        unrelated_state = self.dest_root / "state_5.sqlite"
        unrelated_state.write_bytes(b"dummy sqlite binary content")

        runtime_state_dir = self.dest_root / "agent-framework" / "state" / "workspaces"
        runtime_state_dir.mkdir(parents=True, exist_ok=True)
        runtime_state_file = runtime_state_dir / "session.json"
        runtime_state_file.write_text('{"active_run": "run-123"}', encoding="utf-8")

        custom_agent = self.dest_root / "agents" / "my-custom-analyst.toml"
        custom_agent.write_text('name = "custom-analyst"\nmodel = "gpt-5.6-luna"\n', encoding="utf-8")

        # Customize routing
        routing_path = self.dest_root / "agent-framework" / "routing.json"
        routing_data = json.loads(routing_path.read_text(encoding="utf-8"))
        routing_data["timeout_seconds"] = 1800
        routing_data["providers"]["gemini"]["custom_setting"] = "preserve_me"
        routing_path.write_text(json.dumps(routing_data, indent=2), encoding="utf-8")

        # Customize AGENTS.md outside the marked block
        agents_path = self.dest_root / "AGENTS.md"
        old_agents_text = agents_path.read_text(encoding="utf-8")
        custom_header = "# Personal User Instructions\nAlways execute tests before commit.\n\n"
        custom_footer = "\n\n## Additional User Rules\nDo not delete notes.\n"
        agents_path.write_text(custom_header + old_agents_text + custom_footer, encoding="utf-8")

        # 3. Repeated install (upgrade without --refresh-routing)
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
        )

        # 4. Verify unrelated config and runtime state are completely intact
        self.assertEqual(unrelated_config.read_text(encoding="utf-8"), 'theme = "custom-dark"\nauth_mode = "manual"\n')
        self.assertEqual(unrelated_state.read_bytes(), b"dummy sqlite binary content")
        self.assertEqual(runtime_state_file.read_text(encoding="utf-8"), '{"active_run": "run-123"}')
        self.assertEqual(custom_agent.read_text(encoding="utf-8"), 'name = "custom-analyst"\nmodel = "gpt-5.6-luna"\n')

        # 5. Verify custom routing was preserved
        upgraded_routing = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded_routing.get("timeout_seconds"), 1800)
        self.assertEqual(upgraded_routing["providers"]["gemini"].get("custom_setting"), "preserve_me")

        # 6. Verify AGENTS.md preserved text outside block
        new_agents_text = agents_path.read_text(encoding="utf-8")
        self.assertTrue(new_agents_text.startswith("# Personal User Instructions"))
        self.assertTrue(new_agents_text.endswith("Do not delete notes.\n"))

        # 7. Verify backups directory exists and records prior manifest & replaced files
        backups_base = self.dest_root / "agent-framework" / "backups"
        self.assertTrue(backups_base.is_dir())
        backup_runs = list(backups_base.iterdir())
        self.assertGreaterEqual(len(backup_runs), 1)

        new_manifest = json.loads((self.dest_root / "agent-framework" / "install-manifest.json").read_text(encoding="utf-8"))
        latest_backup = Path(new_manifest['backup_directory'])
        self.assertTrue((latest_backup / "agent-framework" / "install-manifest.json").exists())
        self.assertTrue((latest_backup / "agent-framework" / "routing.json").exists())
        self.assertTrue((latest_backup / "AGENTS.md").exists())

        # 8. Check that new manifest records backup paths
        new_manifest = json.loads((self.dest_root / "agent-framework" / "install-manifest.json").read_text(encoding="utf-8"))
        has_backup_count = 0
        for entry in new_manifest["files"]:
            if entry["backup"] is not None:
                has_backup_count += 1
                self.assertTrue(Path(entry["backup"]).exists())
        self.assertGreater(has_backup_count, 10)

    def test_routing_executable_overrides(self):
        """Explicit --gemini or --claude executable override updates corresponding provider only."""
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
        )

        routing_path = self.dest_root / "agent-framework" / "routing.json"
        initial_routing = json.loads(routing_path.read_text(encoding="utf-8"))
        initial_gemini_exe = initial_routing["providers"]["gemini"]["executable"]

        # Override Claude only
        custom_claude = "C:\\Tools\\CustomClaude\\claude.exe"
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
            claude_override=custom_claude,
        )

        updated_routing = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(updated_routing["providers"]["claude"]["executable"], custom_claude)
        self.assertEqual(updated_routing["providers"]["gemini"]["executable"], initial_gemini_exe)

        # Override Gemini only
        custom_gemini = "C:\\Tools\\CustomAgy\\agy.exe"
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
            gemini_override=custom_gemini,
        )

        updated_routing_2 = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(updated_routing_2["providers"]["gemini"]["executable"], custom_gemini)
        self.assertEqual(updated_routing_2["providers"]["claude"]["executable"], custom_claude)

    def test_muse_upgrade_preserves_choices_and_quota_state(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 9
        data["providers"]["muse"] = {"executable": "custom-muse", "model": "cli-default",
                                     "effort": "high", "heartbeat_seconds": 0, "custom": "keep"}
        data["providers"]["gemini"]["model"] = "operator-choice"
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        quota = self.dest_root / "agent-framework/state/muse-quota.json"
        quota.parent.mkdir(parents=True, exist_ok=True)
        quota.write_bytes(b'{"retry_at":4070908800,"operator":"keep"}')
        expected_quota = quota.read_bytes()
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        resolved = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(resolved["version"], 20)
        self.assertEqual(resolved["providers"]["muse"]["executable"], "custom-muse")
        self.assertEqual(resolved["providers"]["muse"]["model"], "cli-default")
        self.assertEqual(resolved["providers"]["muse"]["effort"], "high")
        self.assertEqual(resolved["providers"]["muse"]["heartbeat_seconds"], 0)
        self.assertEqual(resolved["providers"]["muse"]["custom"], "keep")
        self.assertEqual(resolved["providers"]["muse"]["max_model_steps"], 100)
        self.assertEqual(resolved["providers"]["gemini"]["model"], "operator-choice")
        self.assertEqual(quota.read_bytes(), expected_quota)
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root), muse_override="new-muse")
        overridden = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(overridden["providers"]["muse"]["executable"], "new-muse")
        self.assertEqual(overridden["providers"]["muse"]["model"], "cli-default")
        self.assertEqual(quota.read_bytes(), expected_quota)

    def test_v9_without_muse_adds_defaults_and_preserves_other_settings(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 9
        data["providers"].pop("muse")
        data["providers"]["gemini"]["heartbeat_seconds"] = 0
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        with mock.patch("install.shutil.which", return_value=None):
            install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        resolved = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(resolved["version"], 20)
        self.assertEqual(resolved["providers"]["muse"]["executable"], "muse")
        self.assertEqual(resolved["providers"]["muse"]["model"], "muse-wonder-1.0")
        self.assertEqual(resolved["providers"]["gemini"]["heartbeat_seconds"], 0)
        self.assertTrue((self.dest_root / "skills/ask-muse/SKILL.md").is_file())

    def test_muse_profiles_fresh_and_v10_upgrade(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        fresh = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(fresh["version"], 20)
        self.assertEqual(fresh["providers"]["muse"]["profiles"], {
            "complex": {"model": "muse-wonder-full-1.0", "effort": "medium"},
            "escalation": {"model": "muse-wonder-full-1.0", "effort": "high"}})
        # Simulate v10: no profiles, custom base/executable/timing preserved.
        data = json.loads(json.dumps(fresh))
        data["version"] = 10
        muse = data["providers"]["muse"]
        muse.pop("profiles")
        muse.update(executable="custom-muse", model="cli-default", effort="low",
                    timeout_seconds=123, custom="keep")
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        quota = self.dest_root / "agent-framework/state/muse-quota.json"
        quota.parent.mkdir(parents=True, exist_ok=True)
        quota.write_bytes(b'{"retry_at":4070908800}')
        resolved = resolve_routing(self.source_root, self.dest_root)
        self.assertEqual(resolved["version"], 20)
        muse = resolved["providers"]["muse"]
        self.assertEqual((muse["executable"], muse["model"], muse["effort"], muse["timeout_seconds"], muse["custom"]),
                         ("custom-muse", "cli-default", "low", 123, "keep"))
        self.assertEqual(muse["profiles"]["complex"], {"model": "muse-wonder-full-1.0", "effort": "medium"})
        self.assertEqual(quota.read_bytes(), b'{"retry_at":4070908800}')
        # Positional calling convention still works.
        self.assertEqual(resolve_routing(self.source_root, self.dest_root, None, None, False)["version"], 20)

    def test_muse_profiles_partial_custom_and_repeat(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 10
        data["providers"]["muse"]["profiles"] = {
            "complex": {"model": "operator-full"},
            "escalation": {"effort": "xhigh"}}
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        resolved = resolve_routing(self.source_root, self.dest_root)
        profiles = resolved["providers"]["muse"]["profiles"]
        self.assertEqual(profiles["complex"], {"model": "operator-full", "effort": "medium"})
        self.assertEqual(profiles["escalation"], {"model": "muse-wonder-full-1.0", "effort": "xhigh"})
        routing_path.write_text(json.dumps(resolved), encoding="utf-8")
        self.assertEqual(resolve_routing(self.source_root, self.dest_root), resolved)

    def test_muse_profiles_malformed_rejected_without_overwrite(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        baseline = json.loads(routing_path.read_text(encoding="utf-8"))
        bad_profiles = [[], {"complex": "x"}, {"complex": {"model": ""}},
                        {"complex": {"effort": "bogus"}},
                        {"complex": {"model": "x", "timeout_seconds": 1}},
                        {"unknown": {"model": "x", "effort": "medium"}}]
        for profiles in bad_profiles:
            with self.subTest(profiles=profiles):
                data = json.loads(json.dumps(baseline))
                data["providers"]["muse"]["profiles"] = profiles
                routing_path.write_text(json.dumps(data), encoding="utf-8")
                before = routing_path.read_bytes()
                with self.assertRaises(PreflightError):
                    resolve_routing(self.source_root, self.dest_root)
                self.assertEqual(routing_path.read_bytes(), before)

    def test_fresh_muse_launcher_discovery(self):
        muse_path = str(self.test_dir / "muse.cmd")
        with mock.patch("install.shutil.which", side_effect=lambda command: muse_path if command == "muse" else None):
            install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing = json.loads((self.dest_root / "agent-framework/routing.json").read_text(encoding="utf-8"))
        self.assertEqual(routing["providers"]["muse"]["executable"], os.path.abspath(muse_path))

    def test_jev_defaults_and_preserving_explicit_settings(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing = self.dest_root / 'agent-framework/routing.json'
        original = json.loads(routing.read_text(encoding='utf-8'))
        self.assertTrue(original['capabilities']['jev']['enabled'])
        self.assertEqual(original['capabilities']['jev']['authorization_mode'], 'all_workspaces')
        self.assertEqual(original['capabilities']['jev']['allowed_roots'], [])
        old = dict(original)
        old.pop('capabilities')
        routing.write_text(json.dumps(old), encoding='utf-8')
        migrated = resolve_routing(self.source_root, self.dest_root)
        self.assertEqual(migrated, original)
        customized = original['capabilities']['jev']
        customized.update(enabled=True, allowed_roots=['C:/authorized/project'], max_candidates=25)
        original['capabilities']['unrelated'] = {'preserve': True}
        routing.write_text(json.dumps(original), encoding='utf-8')
        self.assertEqual(resolve_routing(self.source_root, self.dest_root), original)

    def test_jev_preserves_disabled_and_legacy_allowlist(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / 'agent-framework/routing.json'
        original = json.loads(routing_path.read_text(encoding='utf-8'))
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                jev = original['capabilities']['jev']
                jev.pop('authorization_mode', None)
                jev.update(enabled=enabled, allowed_roots=['C:/authorized/project'])
                routing_path.write_text(json.dumps(original), encoding='utf-8')
                result = resolve_routing(self.source_root, self.dest_root)['capabilities']['jev']
                self.assertIs(result['enabled'], enabled)
                self.assertEqual(result['authorization_mode'], 'allowed_roots')
                self.assertEqual(result['allowed_roots'], ['C:/authorized/project'])

    def test_malformed_jev_capability_is_not_silently_replaced(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing = self.dest_root / 'agent-framework/routing.json'
        original = json.loads(routing.read_text(encoding='utf-8'))
        for bad in ([], {'jev': False}, {'jev': {'enabled': 'true'}},
                    {'jev': {'authorization_mode': None}},
                    {'jev': {'authorization_mode': 'all'}}):
            with self.subTest(capabilities=bad):
                original['capabilities'] = bad
                routing.write_text(json.dumps(original), encoding='utf-8')
                with self.assertRaises(PreflightError):
                    resolve_routing(self.source_root, self.dest_root)

    def test_routing_refresh(self):
        """Explicit --refresh-routing re-generates routing.json from routing.example.json."""
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
        )

        routing_path = self.dest_root / "agent-framework" / "routing.json"
        custom_data = json.loads(routing_path.read_text(encoding="utf-8"))
        custom_data["timeout_seconds"] = 5555
        routing_path.write_text(json.dumps(custom_data, indent=2), encoding="utf-8")

        # Upgrade with refresh_routing=True
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
            refresh_routing=True,
        )

        refreshed_data = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(refreshed_data["timeout_seconds"], 900)
        self.assertEqual(refreshed_data["providers"]["gemini"]["timeout_seconds"], 3600)

    def test_v8_review_upgrade_preserves_settings_state_and_is_idempotent(self):
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 7
        data["providers"]["claude"].update({
            "model": "claude-opus-5", "executable": "/custom/claude",
            "effort": "high", "heartbeat_seconds": 0, "timeout_seconds": 1234,
        })
        data["providers"]["deepseek"] = {"enabled": False}
        historical_gemini(data)
        data["providers"]["gemini"]["model"] = "custom-gemini"
        data["custom"] = {"preserve": True}
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        quota = self.dest_root / "agent-framework/state/claude-quota.json"
        quota.parent.mkdir(parents=True)
        quota.write_bytes(b'{"model":"claude-opus-5","retry_at":4070908800}')
        original_quota = quota.read_bytes()
        config = self.dest_root / "config.toml"
        config.write_bytes(b'model = "gpt-6-astra"\r\n')
        role = self.dest_root / "agents/implementer.toml"
        role.write_text('model = "gpt-5.6-luna"\n', encoding="utf-8")

        install_framework(str(self.dest_root), source=str(self.source_root))
        data["version"] = 20
        data["providers"]["claude"]["model"] = "claude-opus-5-6"
        data["providers"].pop("deepseek", None)
        for name in V18_GEMINI_MODELS:
            data["profiles"].pop(name)
        data["providers"]["openai"]["model"] = "gpt-6.3-astra"
        data["profiles"] = upgraded_profiles(data["profiles"])
        self.assertEqual(json.loads(routing_path.read_text(encoding="utf-8")), data)
        self.assertEqual(quota.read_bytes(), original_quota)
        self.assertEqual(config.read_bytes(), b'model = "gpt-6-astra"\r\n')
        self.assertEqual(tomllib.loads(role.read_text(encoding="utf-8"))["model"], "gpt-6.3-astra")
        self.assertIn("claude-opus-5-6", (self.dest_root / "AGENTS.md").read_text(encoding="utf-8"))

        installed = routing_path.read_bytes()
        install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(routing_path.read_bytes(), installed)
        self.assertEqual(quota.read_bytes(), original_quota)

    def test_v8_review_migration_respects_version_and_custom_models(self):
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        baseline = routing_path.read_text(encoding="utf-8")
        cases = [(version, "claude-opus-5", "claude-opus-5-6") for version in (4, 5, 6, 7)]
        cases += [(7, "custom-opus", "custom-opus"), (8, "claude-opus-5", "claude-opus-5"),
                  (10, "custom-future", "custom-future")]
        for version, before, after in cases:
            with self.subTest(version=version, model=before):
                data = json.loads(baseline)
                data["version"] = version
                data["providers"]["claude"]["model"] = before
                data["providers"]["gemini"]["model"] = "gemini-3.8-flash-medium"
                routing_path.write_text(json.dumps(data), encoding="utf-8")
                resolved = resolve_routing(self.source_root, self.dest_root)
                data["version"] = max(version, 20)
                data["providers"]["claude"]["model"] = after
                data["providers"]["gemini"]["model"] = "gemini-4-hydrogen-medium"
                self.assertEqual(resolved, data)

    def test_v20_moves_only_packaged_direct_claude_pins(self):
        path = self.dest_root / "agent-framework/routing.json"
        path.parent.mkdir(parents=True)
        for overlay in (None, REPO_ROOT / "claude/routing.overlay.json"):
            fresh = resolve_routing(self.source_root, self.test_dir / "fresh", routing_overlay=overlay)
            stock = json.loads(json.dumps(fresh))
            stock["version"] = 19
            stock["providers"]["claude"]["model"] = "claude-opus-5-5"
            for name in ("claude-opus", "claude-opus-high"):
                stock["profiles"][name]["model"] = "claude-opus-5-5"
            for name in ("claude-sonnet", "claude-sonnet-high"):
                stock["profiles"][name]["model"] = "claude-sonnet-5-5"
            with self.subTest(host=overlay, case="stock"):
                path.write_text(json.dumps(stock), encoding="utf-8")
                result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                self.assertEqual(result, fresh)
                self.assertEqual(result["profiles"]["agy-opus"]["model"], "claude-opus-5-5-medium")
                self.assertEqual(result["profiles"]["agy-sonnet"]["model"], "claude-sonnet-5-5-medium")
            with self.subTest(host=overlay, case="operator choices"):
                saved = json.loads(json.dumps(stock))
                saved["profiles"]["claude-opus"]["model"] = "opus"
                saved["profiles"]["claude-sonnet"]["model"] = "sonnet"
                saved["profiles"]["claude-sonnet-high"].update(effort="medium", enabled=False)
                saved["profiles"]["my-opus"] = {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}
                saved["profiles"].pop("claude-haiku")
                saved["activities"] = {"planning": ["claude-opus", "my-opus"]}
                path.write_text(json.dumps(saved), encoding="utf-8")
                result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                self.assertEqual(result["profiles"]["claude-opus"]["model"], "opus")
                self.assertEqual(result["profiles"]["claude-sonnet"]["model"], "sonnet")
                self.assertEqual(result["profiles"]["claude-sonnet-high"],
                                 {**saved["profiles"]["claude-sonnet-high"], "model": "claude-sonnet-5-6"})
                self.assertEqual(result["profiles"]["my-opus"], saved["profiles"]["my-opus"])
                self.assertEqual(result["activities"]["planning"], ["claude-opus", "my-opus"])
            for version in (20, 99):
                with self.subTest(host=overlay, case="later explicit 5.5", version=version):
                    saved = json.loads(json.dumps(stock))
                    saved["version"] = version
                    path.write_text(json.dumps(saved), encoding="utf-8")
                    self.assertEqual(resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay), saved)

    def test_v5_global_900_migrates_gemini_lifecycle_defaults_only(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework" / "routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 5
        data["providers"]["gemini"].pop("timeout_seconds")
        data["providers"]["gemini"].pop("termination_grace_seconds")
        data["providers"]["gemini"].pop("heartbeat_seconds")
        data["timeout_seconds"] = 900
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        migrated = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["version"], 20)
        self.assertEqual(migrated["providers"]["gemini"]["timeout_seconds"], 3600)
        self.assertEqual(migrated["providers"]["gemini"]["termination_grace_seconds"], 120)

    def test_v6_default_gemini_timeout_migrates_to_one_hour(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework" / "routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 6
        data["providers"]["gemini"]["timeout_seconds"] = 1800
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        migrated = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["version"], 20)
        self.assertEqual(migrated["providers"]["gemini"]["timeout_seconds"], 3600)

    def test_v6_custom_gemini_timeout_is_preserved(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework" / "routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 6
        data["providers"]["gemini"]["timeout_seconds"] = 2700
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        migrated = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["version"], 20)
        self.assertEqual(migrated["providers"]["gemini"]["timeout_seconds"], 2700)

    def test_preserved_routing_fills_missing_universal_heartbeats_only(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework" / "routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["providers"]["gemini"]["heartbeat_seconds"] = 0
        data["providers"]["claude"].pop("heartbeat_seconds")
        routing_path.write_text(json.dumps(data), encoding="utf-8")

        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        migrated = json.loads(routing_path.read_text(encoding="utf-8"))["providers"]
        self.assertEqual(migrated["gemini"]["heartbeat_seconds"], 0)
        self.assertEqual(migrated["claude"]["heartbeat_seconds"], 60)

    def test_v5_custom_timeout_is_preserved(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework" / "routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 5
        data["providers"]["gemini"].pop("timeout_seconds")
        data["providers"]["gemini"].pop("termination_grace_seconds")
        data["providers"]["gemini"].pop("heartbeat_seconds")
        data["timeout_seconds"] = 5555
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        migrated = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["timeout_seconds"], 5555)
        self.assertNotIn("timeout_seconds", migrated["providers"]["gemini"])

    def test_v5_partial_gemini_timing_preserves_set_values_and_fills_missing_defaults(self):
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework" / "routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 5
        data["timeout_seconds"] = 900
        gemini = data["providers"]["gemini"]
        gemini["timeout_seconds"] = 321
        gemini.pop("termination_grace_seconds")
        gemini.pop("heartbeat_seconds")
        routing_path.write_text(json.dumps(data), encoding="utf-8")
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        migrated = json.loads(routing_path.read_text(encoding="utf-8"))["providers"]["gemini"]
        self.assertEqual(migrated["timeout_seconds"], 321)
        self.assertEqual(migrated["termination_grace_seconds"], 120)
        self.assertEqual(migrated["heartbeat_seconds"], 60)

    def test_dry_run_makes_no_changes(self):
        """--dry-run must perform preflight and make zero changes to disk."""
        # Non-existent target root
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
            dry_run=True,
        )
        self.assertFalse(self.dest_root.exists())

        # Existing target with files
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
        )

        backups_base = self.dest_root / "agent-framework" / "backups"
        prior_backups_count = len(list(backups_base.iterdir())) if backups_base.exists() else 0
        agents_md = self.dest_root / "AGENTS.md"
        prior_agents_mtime = agents_md.stat().st_mtime_ns

        # Run dry run
        install_framework(
            codex_home=str(self.dest_root),
            source=str(self.source_root),
            dry_run=True,
        )

        # No new backups or file modifications
        new_backups_count = len(list(backups_base.iterdir())) if backups_base.exists() else 0
        self.assertEqual(prior_backups_count, new_backups_count)
        self.assertEqual(prior_agents_mtime, agents_md.stat().st_mtime_ns)
        self.assertFalse((self.dest_root / ".agent-framework-install.lock").exists())

    def test_malformed_markers_rejects_without_writes(self):
        """Malformed, duplicate, or reversed markers in AGENTS.md must be rejected before any writes."""
        test_cases = [
            ("begin_only", f"{BEGIN_MARKER}\nSome content\n"),
            ("end_only", f"Some content\n{END_MARKER}\n"),
            ("duplicate_begin", f"{BEGIN_MARKER}\ncontent\n{BEGIN_MARKER}\n{END_MARKER}\n"),
            ("duplicate_end", f"{BEGIN_MARKER}\ncontent\n{END_MARKER}\n{END_MARKER}\n"),
            ("reversed", f"{END_MARKER}\ncontent\n{BEGIN_MARKER}\n"),
            ("broken_comment", f"<!-- BEGIN CODEX MULTI-PROVIDER FRAMEWORK\ncontent\n-->\n"),
        ]

        for label, malformed_text in test_cases:
            case_dir = self.test_dir / f"case_{label}"
            case_dir.mkdir(parents=True, exist_ok=True)
            agents_file = case_dir / "AGENTS.md"
            agents_file.write_text(malformed_text, encoding="utf-8")

            with self.assertRaises(PreflightError, msg=f"Failed to reject case: {label}"):
                install_framework(
                    codex_home=str(case_dir),
                    source=str(self.source_root),
                )

            # Ensure AGENTS.md was unchanged and no framework files were written
            self.assertEqual(agents_file.read_text(encoding="utf-8"), malformed_text)
            self.assertFalse((case_dir / "agent-framework").exists())
            self.assertFalse((case_dir / "agents").exists())
            self.assertFalse((case_dir / "skills").exists())

    def test_file_dir_collisions_preflight(self):
        """Preflight must reject file-directory collisions before writes."""
        # Collision: AGENTS.md is a directory
        col_dir = self.test_dir / "col1"
        col_dir.mkdir(parents=True, exist_ok=True)
        (col_dir / "AGENTS.md").mkdir(parents=True, exist_ok=True)

        with self.assertRaises(PreflightError):
            install_framework(codex_home=str(col_dir), source=str(self.source_root))

        # Collision: agents is a regular file
        col_dir2 = self.test_dir / "col2"
        col_dir2.mkdir(parents=True, exist_ok=True)
        (col_dir2 / "agents").write_text("not a directory", encoding="utf-8")

        with self.assertRaises(PreflightError):
            install_framework(codex_home=str(col_dir2), source=str(self.source_root))

    def test_filesystem_root_and_overlap_rejection(self):
        """Preflight must reject filesystem root and source/destination overlaps."""
        # Filesystem root
        root_path = Path(Path.cwd().anchor)
        with self.assertRaises(PreflightError):
            install_framework(codex_home=str(root_path), source=str(self.source_root))

        # Destination identical to source
        with self.assertRaises(PreflightError):
            install_framework(codex_home=str(self.source_root), source=str(self.source_root))

        # Destination inside source repository
        inside_source = self.source_root / "nested_overlap"
        with self.assertRaises(PreflightError):
            install_framework(codex_home=str(inside_source), source=str(self.source_root))

    def test_symlink_or_junction_rejection(self):
        """Preflight must reject symlink/junction components in target path."""
        target_dir = self.test_dir / "symlink_test"
        target_dir.mkdir(parents=True, exist_ok=True)
        real_agents = target_dir / "real_agents"
        real_agents.mkdir(parents=True, exist_ok=True)
        linked_agents = target_dir / "agents"

        # Create directory junction on Windows or symlink on POSIX
        if sys.platform == "win32":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(linked_agents), str(real_agents)],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                self.skipTest(f"mklink /J not permitted: {res.stderr}")
        else:
            linked_agents.symlink_to(real_agents, target_is_directory=True)

        with self.assertRaises(PreflightError):
            install_framework(codex_home=str(target_dir), source=str(self.source_root))

    def test_missing_source_preflight(self):
        """Preflight must reject installation if required source files are missing."""
        dummy_source = self.test_dir / "dummy_source"
        dummy_source.mkdir(parents=True, exist_ok=True)

        with self.assertRaises(PreflightError):
            install_framework(codex_home=str(self.dest_root), source=str(dummy_source))

        self.assertFalse(self.dest_root.exists())

    def test_existing_lock_refusal(self):
        """Installation must refuse execution if an active install lock exists."""
        self.dest_root.mkdir(parents=True, exist_ok=True)
        lock_file = self.dest_root / ".agent-framework-install.lock"
        lock_file.write_text("pid=99999\n", encoding="utf-8")

        with self.assertRaises(InstallLockError):
            install_framework(codex_home=str(self.dest_root), source=str(self.source_root))

    def test_cli_execution(self):
        """Test invoking install.py via CLI with --codex-home and --dry-run."""
        # Path.home patches do not cross process boundaries. Keep the reader
        # registration and CLI discovery out of the operator's actual home.
        child_env = dict(os.environ, USERPROFILE=str(self.fake_home), HOME=str(self.fake_home))
        # CLI dry run
        res_dry = subprocess.run(
            [sys.executable, str(self.source_root / "install.py"), "--codex-home", str(self.dest_root), "--dry-run"],
            capture_output=True,
            text=True,
            env=child_env,
        )
        self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
        self.assertIn("Dry run requested", res_dry.stdout)
        self.assertFalse(self.dest_root.exists())

        # CLI real run
        res_real = subprocess.run(
            [sys.executable, str(self.source_root / "install.py"), "--codex-home", str(self.dest_root)],
            capture_output=True,
            text=True,
            env=child_env,
        )
        self.assertEqual(res_real.returncode, 0, res_real.stderr)
        self.assertTrue((self.dest_root / "agent-framework" / "install-manifest.json").exists())
        self.assertTrue((self.fake_home / '.gemini/config/agents/framework-reader.md').is_file())

    def make_link(self, link, target, directory=True):
        if sys.platform == 'win32' and directory:
            import _winapi
            try:
                _winapi.CreateJunction(str(target), str(link))
            except OSError as exc:
                # Native codes survive localization; do not hide other errors.
                if exc.winerror in (5, 1314):  # access denied / privilege not held
                    self.skipTest(f'Platform denies junction creation (winerror={exc.winerror})')
                raise
        else:
            try:
                link.symlink_to(target, target_is_directory=directory)
            except OSError as exc:
                self.skipTest(f'Platform cannot create symlink: {exc}')

    def test_junction_creation_uses_native_api(self):
        native = mock.Mock()
        with mock.patch.object(sys, 'platform', 'win32'), mock.patch.dict(sys.modules, {'_winapi': native}):
            self.make_link(self.dest_root, self.fake_home)
        native.CreateJunction.assert_called_once_with(str(self.fake_home), str(self.dest_root))

    def test_junction_permission_skips_are_language_independent(self):
        for code in (5, 1314):
            for message in ('Zugriff verweigert', 'AccÃƒÆ’Ã‚Â¨s refusÃƒÆ’Ã‚Â©'):
                with self.subTest(code=code, message=message):
                    error = OSError(message)
                    error.winerror = code
                    native = mock.Mock()
                    native.CreateJunction.side_effect = error
                    with mock.patch.object(sys, 'platform', 'win32'), mock.patch.dict(sys.modules, {'_winapi': native}):
                        with self.assertRaisesRegex(unittest.SkipTest, f'winerror={code}'):
                            self.make_link(self.dest_root, self.fake_home)

    def test_junction_nonpermission_errors_are_not_skipped(self):
        error = OSError('Access is denied')  # Text alone must not select a skip.
        error.winerror = 183  # already exists
        native = mock.Mock()
        native.CreateJunction.side_effect = error
        with mock.patch.object(sys, 'platform', 'win32'), mock.patch.dict(sys.modules, {'_winapi': native}):
            with self.assertRaises(OSError) as caught:
                self.make_link(self.dest_root, self.fake_home)
        self.assertIs(caught.exception, error)

    def test_linked_root_rejected_before_resolving(self):
        outside = self.test_dir / 'outside'
        outside.mkdir()
        self.make_link(self.dest_root, outside)
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(list(outside.iterdir()), [])

    def test_linked_backups_rejected_before_writes(self):
        framework = self.dest_root / 'agent-framework'
        framework.mkdir(parents=True)
        outside = self.test_dir / 'outside'
        outside.mkdir()
        self.make_link(framework / 'backups', outside)
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertFalse((self.dest_root / 'agents').exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_manifest_collision_preflight(self):
        (self.dest_root / 'agent-framework/install-manifest.json').mkdir(parents=True)
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertFalse((self.dest_root / 'agents').exists())

    def test_bad_routing_preflight_preserves_files(self):
        framework = self.dest_root / 'agent-framework'
        framework.mkdir(parents=True)
        routing = framework / 'routing.json'
        routing.write_bytes(b'{invalid')
        sentinel = framework / 'README.md'
        sentinel.write_bytes(b'original')
        with self.assertRaisesRegex(PreflightError, 'routing.json'):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(sentinel.read_bytes(), b'original')
        self.assertEqual(routing.read_bytes(), b'{invalid')
        self.assertFalse((framework / 'backups').exists())

    def test_missing_runner_and_role_preflight(self):
        for relative in ('scripts/provider_runner.py', 'scripts/test_muse_provider.py',
                         'agents/implementer.toml', 'skills/simplify/SKILL.md'):
            path = self.source_root / relative
            retained = path.with_suffix('.retained')
            path.rename(retained)
            with self.assertRaises(PreflightError):
                install_framework(str(self.dest_root), source=str(self.source_root))
            self.assertFalse(self.dest_root.exists())
            retained.rename(path)

    def test_preserve_instruction_bytes_and_backups(self):
        self.dest_root.mkdir()
        path = self.dest_root / 'AGENTS.md'
        before = b'\xef\xbb\xbf# Personal\r\n\r\n'
        after = b'\r\n\r\n# More\r\n'
        original = before + BEGIN_MARKER.encode() + b'\nold\n' + END_MARKER.encode() + after
        path.write_bytes(original)
        install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertTrue(path.read_bytes().startswith(before))
        self.assertTrue(path.read_bytes().endswith(after))
        manifest = json.loads((self.dest_root / 'agent-framework/install-manifest.json').read_text())
        entry = next(e for e in manifest['files'] if Path(e['path']) == path)
        self.assertEqual(Path(entry['backup']).read_bytes(), original)

    def test_environment_root_and_default(self):
        with mock.patch.dict(os.environ, {'CODEX_HOME': str(self.dest_root)}):
            install_framework(source=str(self.source_root))
        self.assertTrue((self.dest_root / 'AGENTS.md').exists())
        default_home = self.test_dir / 'default-home'
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch('install.Path.home', return_value=default_home):
            install_framework(source=str(self.source_root))
        self.assertTrue((default_home / '.codex/AGENTS.md').exists())

    def test_missing_providers_and_policy_update(self):
        with mock.patch('install.shutil.which', return_value=None):
            install_framework(str(self.dest_root), source=str(self.source_root))
        routing = json.loads((self.dest_root / 'agent-framework/routing.json').read_text())
        self.assertEqual(routing['providers']['gemini']['executable'], 'agy')
        self.assertEqual(routing['providers']['claude']['executable'], 'claude')
        policy = self.source_root / 'GLOBAL_POLICY.md'
        policy.write_text('Updated policy {{CODEX_ROOT}}', encoding='utf-8')
        install_framework(str(self.dest_root), source=str(self.source_root))
        text = (self.dest_root / 'AGENTS.md').read_text()
        self.assertIn('Updated policy ' + self.dest_root.resolve().as_posix(), text)
        self.assertEqual(text.count(BEGIN_MARKER), 1)

    def test_linked_source_rejected(self):
        alias = self.test_dir / 'source-link'
        self.make_link(alias, self.source_root)
        with self.assertRaisesRegex(PreflightError, 'physical path'):
            install_framework(str(self.dest_root), source=str(alias))
        self.assertFalse(self.dest_root.exists())

    def test_partial_failure_retains_original_backups_and_releases_lock(self):
        self.dest_root.mkdir()
        personal = self.dest_root / 'AGENTS.md'
        personal.write_bytes(b'Original personal policy\r\n')
        write_bytes = Path.write_bytes
        def fail_policy_write(path, content):
            if path == personal:
                raise OSError('injected disk failure')
            return write_bytes(path, content)
        with mock.patch('install.Path.write_bytes', new=fail_policy_write):
            with self.assertRaisesRegex(OSError, 'injected disk failure'):
                install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(personal.read_bytes(), b'Original personal policy\r\n')
        backups = list((self.dest_root / 'agent-framework/backups').glob('*/AGENTS.md'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), personal.read_bytes())
        self.assertFalse((self.dest_root / '.agent-framework-install.lock').exists())
        self.assertFalse((self.dest_root / 'agent-framework/install-manifest.json').exists())


    def test_fresh_install_contains_no_deepseek(self):
        """Fresh install includes Muse but no retired DeepSeek route."""
        install_framework(codex_home=str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework" / "routing.json"
        routing = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(routing.get("version"), 20)
        self.assertIn("gemini", routing["providers"])
        self.assertIn("claude", routing["providers"])
        self.assertNotIn("deepseek", routing["providers"])

    def test_upgrade_from_pre_v5_and_v8_removes_deepseek_and_preserves_unrelated(self):
        """Upgrades from pre-v5 (v4) and v8 remove legacy providers.deepseek while preserving unrelated settings and quota files."""
        # Case 1: Upgrade from pre-v5 (v4) with legacy deepseek entry
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        v4_data = {
            "version": 4,
            "providers": {
                "gemini": {"executable": "agy", "model": "gemini-custom-ultra", "timeout_seconds": 3600},
                "deepseek": {"executable": "codex", "model": "deepseek-flash", "profile": "deepseek"},
                "claude": {"executable": "claude", "model": "claude-opus-5", "effort": "medium"},
            },
            "custom_field": "custom_v4_value",
        }
        routing_path.write_text(json.dumps(v4_data, indent=2), encoding="utf-8")
        quota = self.dest_root / "agent-framework/state/claude-quota.json"
        quota.parent.mkdir(parents=True, exist_ok=True)
        quota.write_bytes(b'{"model":"claude-opus-5","retry_at":4070908800}')
        original_quota = quota.read_bytes()

        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded_v4 = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded_v4.get("version"), 20)
        self.assertNotIn("deepseek", upgraded_v4["providers"])
        self.assertEqual(upgraded_v4["providers"]["gemini"]["model"], "gemini-custom-ultra")
        self.assertEqual(upgraded_v4["providers"]["claude"]["model"], "claude-opus-5-6")
        self.assertEqual(upgraded_v4["custom_field"], "custom_v4_value")
        self.assertEqual(quota.read_bytes(), original_quota)

        # Case 2: Upgrade from v8 with legacy deepseek entry
        v8_data = {
            "version": 8,
            "providers": {
                "gemini": {"executable": "agy", "model": "gemini-2.5-pro", "timeout_seconds": 3600},
                "deepseek": {"executable": "codex", "model": "deepseek-flash", "enabled": True},
                "claude": {"executable": "/custom/claude", "model": "claude-opus-5-6", "effort": "high"},
            },
            "custom_v8_setting": 42,
        }
        routing_path.write_text(json.dumps(v8_data, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded_v8 = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded_v8.get("version"), 20)
        self.assertNotIn("deepseek", upgraded_v8["providers"])
        self.assertEqual(upgraded_v8["providers"]["gemini"]["model"], "gemini-2.5-pro")
        self.assertEqual(upgraded_v8["providers"]["claude"]["executable"], "/custom/claude")
        self.assertEqual(upgraded_v8["custom_v8_setting"], 42)
        self.assertEqual(quota.read_bytes(), original_quota)

    def test_repeated_upgrade_idempotent(self):
        """Repeated installation on upgraded config is idempotent and does not re-add deepseek."""
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        first_installed_bytes = routing_path.read_bytes()

        # Second install
        install_framework(str(self.dest_root), source=str(self.source_root))
        second_installed_bytes = routing_path.read_bytes()
        self.assertEqual(first_installed_bytes, second_installed_bytes)
        routing = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(routing.get("version"), 20)
        self.assertNotIn("deepseek", routing["providers"])

    def test_retired_custom_credential_stays_filtered_after_upgrade(self):
        from scripts.provider_runner import child_environment, retired_secrets

        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        data = json.loads(routing_path.read_text(encoding="utf-8"))
        data["version"] = 8
        data["providers"]["deepseek"] = {"api_key_env": "CUSTOM_RETIRED_DS_KEY"}
        data["retired_secret_env_vars"] = ["OLDER_RETIRED_KEY"]
        routing_path.write_text(json.dumps(data), encoding="utf-8")

        install_framework(str(self.dest_root), source=str(self.source_root))
        upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertNotIn("deepseek", upgraded["providers"])
        self.assertEqual(upgraded["retired_secret_env_vars"],
                         ["OLDER_RETIRED_KEY", "CUSTOM_RETIRED_DS_KEY"])
        credentials = {"CUSTOM_RETIRED_DS_KEY": "fixture-retired-secret",
                       "OLDER_RETIRED_KEY": "fixture-older-secret"}
        with mock.patch.dict(os.environ, credentials):
            for provider in ("gemini", "claude", "git"):
                child = child_environment(upgraded, provider)
                self.assertTrue(all(name not in child for name in credentials))
            captured = dict(retired_secrets(upgraded))
            self.assertTrue(all(captured[name] == value for name, value in credentials.items()))
        self.assertNotIn("fixture-retired-secret", routing_path.read_text(encoding="utf-8"))
        installed = routing_path.read_bytes()
        install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(routing_path.read_bytes(), installed)

    def test_deepseek_cli_flag_removed(self):
        """Passing --deepseek to install.py is rejected by argument parsing."""
        res = subprocess.run(
            [sys.executable, str(self.source_root / "install.py"), "--codex-home", str(self.dest_root), "--deepseek", "codex"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("unrecognized arguments", res.stderr)

    def test_malformed_routing_version_fails_preflight(self):
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        routing = json.loads(routing_path.read_text(encoding="utf-8"))
        for bad_version in ("5", True, 5.0):
            with self.subTest(version=bad_version):
                routing["version"] = bad_version
                routing_path.write_text(json.dumps(routing), encoding="utf-8")
                with self.assertRaisesRegex(PreflightError, "version must be an integer"):
                    install_framework(str(self.dest_root), source=str(self.source_root))

    def test_positional_calling_convention_backward_compatibility(self):
        """Legacy 6 positional arguments (codex_home, dry_run, gemini, claude, refresh_routing, source) must work without shift."""
        install_framework(
            str(self.dest_root),  # codex_home
            False,                # dry_run
            None,                 # gemini_override
            None,                 # claude_override
            False,                # refresh_routing
            str(self.source_root) # source
        )
        routing_path = self.dest_root / "agent-framework/routing.json"
        self.assertTrue(routing_path.exists())
        routing = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(routing.get("version"), 20)
        self.assertNotIn("deepseek", routing["providers"])
        self.assertIn("gemini", routing["providers"])
        self.assertIn("claude", routing["providers"])

    def test_malformed_source_routing_fails_preflight_before_mutation(self):
        """During migration with preserving routing, malformed source routing.example.json must raise PreflightError before mutation."""
        # 1. Initial install
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        original_routing_bytes = routing_path.read_bytes()

        # 2. Corrupt source routing.example.json
        (self.source_root / "routing.example.json").write_text("{malformed json", encoding="utf-8")

        # 3. Upgrade with preserving routing
        with self.assertRaises(PreflightError) as ctx:
            install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        self.assertIn("routing", str(ctx.exception).lower())

        # 4. Verify no mutation occurred on target
        self.assertEqual(routing_path.read_bytes(), original_routing_bytes)

    def test_workflow_default_merged_on_upgrade(self):
        """Ordinary install merges missing workflow.require_jev_evidence=true default while preserving config."""
        # 1. Install initially
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        routing = json.loads(routing_path.read_text(encoding="utf-8"))
        # Strip workflow to simulate legacy pre-workflow configuration
        routing.pop("workflow", None)
        routing["capabilities"]["jev"]["enabled"] = True
        routing["capabilities"]["jev"]["allowed_roots"] = ["C:/dev/test"]
        routing_path.write_text(json.dumps(routing, indent=2), encoding="utf-8")

        # 2. Upgrade without refresh_routing
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)

        # 3. Verify workflow.require_jev_evidence merged, Jev enabled/allowed_roots preserved
        upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertIn("workflow", upgraded)
        self.assertIs(upgraded["workflow"].get("require_jev_evidence"), True)
        self.assertIs(upgraded["capabilities"]["jev"]["enabled"], True)
        self.assertEqual(upgraded["capabilities"]["jev"]["allowed_roots"], ["C:/dev/test"])

    def test_workflow_explicit_false_and_true_preserved_on_upgrade(self):
        """Explicit operator workflow settings (true/false) and custom fields are preserved on upgrade."""
        for explicit_value in (False, True):
            with self.subTest(explicit_value=explicit_value):
                install_framework(str(self.dest_root), source=str(self.source_root))
                routing_path = self.dest_root / "agent-framework/routing.json"
                routing = json.loads(routing_path.read_text(encoding="utf-8"))
                routing["workflow"] = {
                    "require_jev_evidence": explicit_value,
                    "custom_unrelated_setting": "preserved_value",
                }
                routing_path.write_text(json.dumps(routing, indent=2), encoding="utf-8")

                install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)

                upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
                self.assertIs(upgraded["workflow"].get("require_jev_evidence"), explicit_value)
                self.assertEqual(upgraded["workflow"].get("custom_unrelated_setting"), "preserved_value")

    def test_workflow_validation_rejects_invalid_types(self):
        """Non-dict workflow or non-boolean require_jev_evidence raises PreflightError."""
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"

        # Non-dict workflow
        routing = json.loads(routing_path.read_text(encoding="utf-8"))
        routing["workflow"] = "not_a_dict"
        routing_path.write_text(json.dumps(routing, indent=2), encoding="utf-8")
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)

        # Non-bool require_jev_evidence (string)
        routing["workflow"] = {"require_jev_evidence": "true"}
        routing_path.write_text(json.dumps(routing, indent=2), encoding="utf-8")
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)

        # Non-bool require_jev_evidence (int)
        routing["workflow"] = {"require_jev_evidence": 1}
        routing_path.write_text(json.dumps(routing, indent=2), encoding="utf-8")
        with self.assertRaises(PreflightError):
            install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)

    def test_inception_installed_and_manifest_recorded(self):
        """Fresh install includes mercury provider and reader scripts with manifest sha256 hashes."""
        install_framework(str(self.dest_root), source=str(self.source_root))
        manifest_path = self.dest_root / "agent-framework/install-manifest.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        installed_files = {Path(entry["path"]).name: entry for entry in manifest.get("files", [])}
        for name in ("mercury_provider.py", "mercury_reader.py", "test_mercury_provider.py", "test_mercury_reader.py"):
            target_path = self.dest_root / "agent-framework" / "scripts" / name
            self.assertTrue(target_path.is_file(), f"Missing installed file: {name}")
            self.assertIn(name, installed_files, f"File not recorded in manifest: {name}")
            entry = installed_files[name]
            self.assertEqual(entry["sha256"].lower(), hashlib.sha256(target_path.read_bytes()).hexdigest().lower())

    def test_inception_installed_command_starts_offline(self):
        import importlib.util
        install_framework(str(self.dest_root), source=str(self.source_root))
        framework = self.dest_root / 'agent-framework'
        spec = importlib.util.spec_from_file_location('installed_runner', framework/'scripts/provider_runner.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        config = json.loads((framework/'routing.json').read_text())
        _, provider = module.effective_activity_provider(config, 'mercury-explorer')
        provider['executable'] = sys.executable
        output = self.test_dir/'offline-output'
        output.mkdir()
        # Fake key and missing task fail before transport creation or registry access.
        command = module.command_for('review', provider, '', 180, self.test_dir, 'low',
                                     'inception', output, activity='exploration')
        self.assertEqual(Path(command[1]), framework/'scripts/mercury_provider.py')
        self.assertTrue(Path(command[1]).is_file())
        env = dict(os.environ, INCEPTION_API_KEY='offline-fixture-key', MERCURY_REDACTION_DIGESTS='[]')
        completed = subprocess.run(command, env=env, cwd=self.test_dir, capture_output=True, timeout=10)
        self.assertEqual(completed.returncode, 1, completed.stderr)
        events = [json.loads(line) for line in completed.stdout.decode().splitlines()]
        self.assertEqual(events[-1]['event'], 'mercury.terminal')
        self.assertEqual(events[-1]['status'], 'setup_error')
        self.assertNotIn('offline-fixture-key', completed.stdout.decode())

    def test_inception_routing_upgrade_and_api_key_not_persisted(self):
        """Upgrading routing adds inception provider and mercury-explorer profile safely, preserving routes and never persisting API keys."""
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        routing = json.loads(routing_path.read_text(encoding="utf-8"))
        routing["version"] = 17
        # Strip inception provider and mercury-explorer profile to simulate older install
        routing.get("providers", {}).pop("inception", None)
        routing.get("profiles", {}).pop("mercury-explorer", None)
        # Add an accidental api_key in an existing provider or state
        routing["providers"]["openai"]["custom_field"] = "kept"
        routing_path.write_text(json.dumps(routing, indent=2), encoding="utf-8")

        # Upgrade preserving routes with INCEPTION_API_KEY in environment
        with mock.patch.dict(os.environ, {"INCEPTION_API_KEY": "secret-inception-key"}):
            resolved = resolve_routing(self.source_root, self.dest_root)

        # Inception provider and profile are added
        self.assertIn("inception", resolved["providers"])
        self.assertIn("mercury-explorer", resolved["profiles"])
        # Existing operator choices and routes preserved
        self.assertEqual(resolved["providers"]["openai"]["custom_field"], "kept")
        self.assertEqual(len(resolved["activities"]), 16)
        for act, chain in resolved["activities"].items():
            self.assertNotIn("mercury-explorer", chain)
        # API key is never written to routing config
        self.assertNotIn("api_key", resolved["providers"]["inception"])
        self.assertNotIn("INCEPTION_API_KEY", resolved["providers"]["inception"])
        raw_text = json.dumps(resolved)
        self.assertNotIn("secret-inception-key", raw_text)


    def test_upgrade_adds_missing_structured_thinking_preserving_custom_chains_and_quota(self):
        """Upgrade adds missing structured_thinking activity with default chain without touching custom chains or quota."""
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        routing = json.loads(routing_path.read_text(encoding="utf-8"))

        # Simulate a customized install at the current version.
        # 1. Missing structured_thinking activity
        routing["activities"].pop("structured_thinking", None)
        # 2. Custom chain on implementation
        routing["activities"]["implementation"] = ["openai-astra-medium"]
        # 3. Custom provider setting and existing quota evidence
        routing["providers"]["openai"]["custom_timeout"] = 9999
        routing_path.write_text(json.dumps(routing, indent=2), encoding="utf-8")
        quota_path = routing_path.parent / "state" / "claude-quota.json"
        quota_path.parent.mkdir(exist_ok=True)
        quota_bytes = b'{"retry_at":4070908800,"reason":"operator_report"}\r\n'
        quota_path.write_bytes(quota_bytes)

        install_framework(str(self.dest_root), source=str(self.source_root))
        resolved = json.loads(routing_path.read_text(encoding="utf-8"))

        # Missing activity added with packaged defaults
        self.assertIn("structured_thinking", resolved["activities"])
        self.assertEqual(resolved["activities"]["structured_thinking"],
                         ["claude-sonnet", "agy-sonnet", "openai-astra-medium", "gemini-neon-high",
                          "gemini-hydrogen", "muse-wonder"])
        # Custom chain preserved
        self.assertEqual(resolved["activities"]["implementation"], ["openai-astra-medium"])
        # Provider customization and quota bytes preserved
        self.assertEqual(resolved["providers"]["openai"]["custom_timeout"], 9999)
        self.assertEqual(quota_path.read_bytes(), quota_bytes)

    def test_fresh_codex_and_claude_routes_preserve_surviving_v18_order(self):
        """Fresh installs retain surviving v18 priorities on both hosts."""
        # 1. Fresh Codex install
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        config = json.loads(routing_path.read_text(encoding="utf-8"))

        self.assertEqual(config.get("version"), 20)
        self.assertEqual(config["profiles"]["gemini-hydrogen"], {
            "provider": "gemini",
            "model": "gemini-4-hydrogen-medium",
            "effort": "medium"
        })
        self.assertEqual(config["profiles"]["gemini-neon"], {
            "provider": "gemini",
            "model": "gemini-4-neon-medium",
            "effort": "medium"
        })
        self.assertEqual(config["profiles"]["gemini-neon-high"], {
            "provider": "gemini",
            "model": "gemini-4-neon-high",
            "effort": "high"
        })
        self.assertEqual(config["profiles"]["gemini-neon-orchestrator"], {
            "provider": "gemini",
            "model": "gemini-pro-orchestrator-neon"
        })
        self.assertNotIn("effort", config["profiles"]["gemini-neon-orchestrator"])
        self.assertEqual(config["providers"]["gemini"]["model"], "gemini-4-hydrogen-medium")
        self.assertEqual(config["activities"]["implementation"], [
            "gemini-hydrogen",
            "agy-sonnet",
            "claude-sonnet",
            "openai-astra-medium",
            "gemini-neon-orchestrator",
            "gemini-neon",
            "gemini-helium-high",
            "muse-wonder",
        ])

        # 2. Fresh Claude overlay routing resolution
        claude_root = self.test_dir / "target_claude"
        claude_config = resolve_routing(self.source_root, claude_root,
                                        routing_overlay=REPO_ROOT / "claude/routing.overlay.json")
        self.assertEqual(claude_config.get("version"), 20)
        self.assertEqual(claude_config["activities"]["implementation"], [
            "gemini-hydrogen",
            "claude-sonnet",
            "openai-astra-low",
            "gemini-neon-orchestrator",
            "gemini-neon",
            "gemini-helium-high",
            "muse-wonder",
        ])

        high_activities = {
            "planning", "implementation_complex", "test_design", "implementation_long_horizon",
            "orchestration", "structured_thinking", "security_review", "deep_review",
        }
        implementations = {"implementation", "implementation_complex", "implementation_long_horizon"}
        helium_profiles = {
            "gemini-helium": {"provider": "gemini", "model": "gemini-helium-medium", "effort": "medium"},
            "gemini-helium-high": {"provider": "gemini", "model": "gemini-helium-high", "effort": "high"},
        }
        for host, fresh, previous, v17 in (
            ("codex", config, V16_ACTIVITY_DEFAULTS, V17_ACTIVITY_DEFAULTS),
            ("claude", claude_config, CLAUDE_V16_ACTIVITY_DEFAULTS, CLAUDE_V17_ACTIVITY_DEFAULTS),
        ):
            self.assertEqual(set(fresh["activities"]), set(previous))
            self.assertEqual(len(fresh["activities"]), 16)
            for profile, definition in helium_profiles.items():
                self.assertEqual(fresh["profiles"][profile], definition)
            for activity, chain in fresh['activities'].items():
                with self.subTest(host=host, activity=activity):
                    expected = list(previous[activity])
                    standalone = "gemini-neon-high" if activity in high_activities else "gemini-neon"
                    if activity == "planning":
                        pos = 0
                    elif activity in ("implementation_complex", "test_design"):
                        pos = 1
                    elif activity == "implementation_long_horizon":
                        pos = 2
                    elif activity == "refactor_audit":
                        pos = 2 if expected[:2] == ["gemini-hydrogen", "gemini-flash"] else 1
                    elif activity in ("orchestration", "structured_thinking", "independent_review",
                                      "security_review", "deep_review"):
                        pos = next(i for i, p in enumerate(expected)
                                   if p in ("gemini-hydrogen", "gemini-hydrogen-high"))
                    else:
                        pos = len(expected)
                    expected.insert(pos, standalone)
                    if activity in implementations:
                        orch_pos = (expected.index("gemini-neon") if activity == "implementation"
                                    else len(expected))
                        expected.insert(orch_pos, "gemini-neon-orchestrator")
                    else:
                        self.assertNotIn("gemini-neon-orchestrator", chain)
                    self.assertEqual(v17[activity], expected)
                    if activity in ("exploration", "testing", "verification", "documentation"):
                        expected.insert(expected.index("gemini-hydrogen"), "gemini-helium")
                    elif activity == "implementation":
                        expected.append("gemini-helium-high")
                    # v20 renames the OpenAI routes and puts Muse after every subscription.
                    muse_last = lambda names: sorted(without_retired(names), key=lambda p: p.startswith("muse-"))
                    self.assertEqual(chain, muse_last(expected))
                    self.assertEqual(len(chain), len(set(chain)))
                    # Exactly one standalone Neon per activity; relative order of v16 profiles retained.
                    neon_standalone = [p for p in chain if p in ("gemini-neon", "gemini-neon-high")]
                    self.assertEqual(neon_standalone, [standalone])
                    non_neon = [p for p in chain
                                if p not in helium_profiles and
                                p not in ("gemini-neon", "gemini-neon-high", "gemini-neon-orchestrator")]
                    self.assertEqual(non_neon, muse_last(previous[activity]))
                    for flash, hydrogen, effort in (
                        ('gemini-flash', 'gemini-hydrogen', 'medium'),
                        ('gemini-flash-high', 'gemini-hydrogen-high', 'high'),
                    ):
                        if flash in previous[activity]:
                            self.assertIn(hydrogen, chain)
                            self.assertEqual(fresh['profiles'][hydrogen], {
                                'provider': 'gemini', 'model': 'gemini-4-hydrogen-' + effort,
                                'effort': effort,
                            })
            self.assertEqual(fresh['providers']['gemini']['model'], 'gemini-4-hydrogen-medium')
            self.assertFalse(set(fresh['profiles']) & V18_GEMINI_MODELS.keys())

    def test_v16_v15_upgrade_all_routes_preserves_state_and_reinstall_bytes(self):
        for host in ('codex', 'claude'):
            with self.subTest(host=host):
                root = self.test_dir / host
                kwargs = ({'host': 'claude', 'claude_home': str(root)} if host == 'claude'
                          else {'codex_home': str(root)})
                if host == 'claude':
                    shutil.copytree(REPO_ROOT / 'claude', self.source_root / 'claude')
                with mock.patch('builtins.print'):
                    install_framework(source=str(self.source_root), **kwargs)
                path = root / 'agent-framework/routing.json'
                fresh = json.loads(path.read_text())
                saved = json.loads(path.read_text())
                saved['version'] = 15
                historical_gemini(saved)
                saved['activities'] = (CLAUDE_V15_ACTIVITY_DEFAULTS if host == 'claude'
                                       else V15_ACTIVITY_DEFAULTS)
                saved['profiles'].pop('gemini-hydrogen-high')
                saved['providers']['gemini']['executable'] = 'operator-agy'
                saved['providers']['gemini']['timeout_seconds'] = 1234
                path.write_text(json.dumps(saved))
                state = path.parent / 'state'
                state.mkdir(exist_ok=True)
                fixtures = {name: b'untouched quota evidence\r\n' for name in (
                    'gemini-quota.json', 'gemini-account-quota.json', 'gemini-flash-quota.json',
                    'gemini-claude-quota.json', 'gemini-argon-quota.json', 'claude-quota.json')}
                for name, content in fixtures.items():
                    (state / name).write_bytes(content)
                with mock.patch('builtins.print'):
                    install_framework(source=str(self.source_root), **kwargs)
                upgraded = json.loads(path.read_text())
                self.assertEqual(upgraded['activities'], fresh['activities'])
                self.assertEqual(upgraded['profiles'], fresh['profiles'])
                self.assertEqual(upgraded['version'], 20)
                self.assertEqual(upgraded['providers']['gemini']['executable'], 'operator-agy')
                self.assertEqual(upgraded['providers']['gemini']['timeout_seconds'], 1234)
                before = path.read_bytes()
                with mock.patch('builtins.print'):
                    install_framework(source=str(self.source_root), **kwargs)
                self.assertEqual(path.read_bytes(), before)
                for name, content in fixtures.items():
                    self.assertEqual((state / name).read_bytes(), content)

    def test_claude_v13_structured_thinking_promotes_only_the_shipped_chain(self):
        overlay = REPO_ROOT / 'claude/routing.overlay.json'
        fresh = resolve_routing(self.source_root, self.test_dir / 'fresh', routing_overlay=overlay)
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        shipped = ['claude-sonnet', 'agy-sonnet', 'openai-sol', 'gemini-flash', 'muse-wonder']
        custom = ['openai-sol', 'agy-sonnet', 'claude-sonnet', 'gemini-flash', 'muse-wonder']
        for saved, expected in ((shipped, fresh['activities']['structured_thinking']), (custom, without_retired(custom))):
            with self.subTest(saved=saved):
                config = {**fresh, 'version': 13, 'activities': {'structured_thinking': saved}}
                path.write_text(json.dumps(config), encoding='utf-8')
                upgraded = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                self.assertEqual(upgraded['activities']['structured_thinking'], expected)

    def test_v16_preserves_custom_profiles_on_both_sides_of_every_flash_slot(self):
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        for claude_host in (False, True):
            overlay = REPO_ROOT / 'claude/routing.overlay.json' if claude_host else None
            fresh = resolve_routing(self.source_root, self.test_dir / 'fresh', routing_overlay=overlay)
            previous = CLAUDE_V15_ACTIVITY_DEFAULTS if claude_host else V15_ACTIVITY_DEFAULTS
            for activity, chain in previous.items():
                flash = next(p for p in chain if p in ('gemini-flash', 'gemini-flash-high'))
                hydrogen = flash.replace('flash', 'hydrogen')
                for profile in (flash, hydrogen):
                    for customization in ({'model': 'operator-model'}, {'effort': 'low'},
                                          {'provider': 'openai', 'model': 'operator-model'},
                                          {'enabled': False}):
                        for missing in (False, True):
                            with self.subTest(host=claude_host, activity=activity, profile=profile,
                                              customization=customization, missing=missing):
                                config = json.loads(json.dumps(fresh))
                                config['version'] = 15
                                historical_gemini(config)
                                # Keep unrelated activities out of this profile-specific case.
                                config['activities'] = {} if missing else {activity: chain}
                                config['profiles'][profile].update(customization)
                                path.write_text(json.dumps(config))
                                retired = profile == flash and customization in ({'effort': 'low'}, {'enabled': False})
                                if customization == {'enabled': False} and profile in chain and not missing and not retired:
                                    before = path.read_bytes()
                                    with self.assertRaisesRegex(PreflightError, "references unknown or disabled profile"):
                                        resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                                    self.assertEqual(path.read_bytes(), before)
                                    continue
                                result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                                if retired:
                                    self.assertNotIn(profile, result['profiles'])
                                else:
                                    self.assertEqual(result['profiles'][profile], config['profiles'][profile])
                                if missing:
                                    self.assertNotIn(hydrogen, result['activities'][activity])
                                    if retired:
                                        self.assertNotIn(flash, result['activities'][activity])
                                else:
                                    expected = renamed([p for p in chain if p not in V18_GEMINI_MODELS or
                                                (p == flash == profile and not retired)])
                                    self.assertEqual(result['activities'][activity], expected)
                                path.write_text(json.dumps(result))
                                self.assertEqual(resolve_routing(self.source_root, self.dest_root,
                                                                routing_overlay=overlay), result)

    def test_v16_saved_custom_pilot_and_future_chains_are_not_pattern_rewritten(self):
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        for claude_host in (False, True):
            overlay = REPO_ROOT / 'claude/routing.overlay.json' if claude_host else None
            fresh = resolve_routing(self.source_root, self.test_dir / 'fresh', routing_overlay=overlay)
            v15_defaults = CLAUDE_V15_ACTIVITY_DEFAULTS if claude_host else V15_ACTIVITY_DEFAULTS
            v16_defaults = CLAUDE_V16_ACTIVITY_DEFAULTS if claude_host else V16_ACTIVITY_DEFAULTS
            v17_defaults = CLAUDE_V17_ACTIVITY_DEFAULTS if claude_host else V17_ACTIVITY_DEFAULTS
            for version, previous in ((15, v15_defaults), (16, v16_defaults), (17, v16_defaults),
                                      (18, v17_defaults), (99, v17_defaults)):
                for custom in (False, True):
                    with self.subTest(host=claude_host, version=version, custom=custom):
                        config = json.loads(json.dumps(fresh))
                        config['version'] = version
                        historical_gemini(config)
                        config['activities'] = json.loads(json.dumps(previous))
                        if custom:
                            for activity, chain in config['activities'].items():
                                # Recognizable Flash/Hydrogen slots in a reordered operator policy stay intact.
                                chain.reverse()
                            config['activities']['exploration'].insert(0, 'mercury-explorer')
                        path.write_text(json.dumps(config))
                        result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                        if version == 99:
                            expected = config['activities']
                        elif custom or version >= 17:
                            expected = {name: without_retired(chain) for name, chain in config['activities'].items()}
                        else:
                            expected = fresh['activities']
                        self.assertEqual(result['activities'], expected)
                        self.assertEqual(result['version'], max(version, 20))
                        path.write_text(json.dumps(result))
                        self.assertEqual(resolve_routing(self.source_root, self.dest_root,
                                                        routing_overlay=overlay), result)

    def test_v14_upgrade_untouched_old_packaged_chains_promote_hydrogen(self):
        """Untouched pre-v12, v12 and v13 chains and the legacy pin move to Hydrogen."""
        # Case A: Untouched pre-v12 default
        routing_path = self.dest_root / "agent-framework/routing.json"
        routing_path.parent.mkdir(parents=True, exist_ok=True)
        v5_data = {
            "version": 5,
            "providers": {
                "gemini": {"executable": "agy", "model": "gemini-3.8-flash-medium", "timeout_seconds": 3600},
                "claude": {"executable": "claude", "model": "claude-opus-5-6", "effort": "medium"},
                "muse": {"executable": "muse", "model": "muse-wonder-1.0", "effort": "medium"},
                "openai": {"executable": "codex", "model": "gpt-6.1-sol", "effort": "medium"}
            }
        }
        routing_path.write_text(json.dumps(v5_data, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded_v5 = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded_v5.get("version"), 20)
        self.assertEqual(upgraded_v5["providers"]["gemini"]["model"], "gemini-4-hydrogen-medium")
        self.assertEqual(upgraded_v5["activities"]["implementation"], [
            "gemini-hydrogen",
            "agy-sonnet",
            "claude-sonnet",
            "openai-astra-medium",
            "gemini-neon-orchestrator",
            "gemini-neon",
            "gemini-helium-high",
            "muse-wonder",
        ])

        # Case B: Untouched v12 standard Codex chain
        install_framework(str(self.dest_root), source=str(self.source_root))
        v12_config = json.loads(routing_path.read_text(encoding="utf-8"))
        v12_config["version"] = 12
        historical_gemini(v12_config)
        v12_config["activities"]["implementation"] = [
            "gemini-flash", "muse-wonder", "claude-sonnet", "openai-sol"
        ]
        v12_config["profiles"].pop("gemini-hydrogen", None)
        routing_path.write_text(json.dumps(v12_config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded_v12 = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded_v12.get("version"), 20)
        self.assertEqual(upgraded_v12["providers"]["gemini"]["model"], "gemini-4-hydrogen-medium")
        self.assertIn("gemini-hydrogen", upgraded_v12["profiles"])
        self.assertEqual(upgraded_v12["activities"]["implementation"], [
            "gemini-hydrogen",
            "agy-sonnet",
            "claude-sonnet",
            "openai-astra-medium",
            "gemini-neon-orchestrator",
            "gemini-neon",
            "gemini-helium-high",
            "muse-wonder",
        ])

        # Case C: Untouched v13 standard Claude chain
        v13_config = json.loads(routing_path.read_text(encoding="utf-8"))
        v13_config["version"] = 13
        historical_gemini(v13_config)
        v13_config["activities"]["implementation"] = [
            "gemini-flash", "muse-wonder", "claude-sonnet", "openai-luna"
        ]
        v13_config["profiles"].pop("gemini-hydrogen", None)
        routing_path.write_text(json.dumps(v13_config, indent=2), encoding="utf-8")
        upgraded_v13 = resolve_routing(self.source_root, self.dest_root,
                                      routing_overlay=REPO_ROOT / 'claude/routing.overlay.json')
        self.assertEqual(upgraded_v13.get("version"), 20)
        self.assertEqual(upgraded_v13["activities"]["implementation"], [
            "gemini-hydrogen",
            "claude-sonnet",
            "openai-astra-low",
            "gemini-neon-orchestrator",
            "gemini-neon",
            "gemini-helium-high",
            "muse-wonder",
        ])

    def test_v14_preserves_unused_custom_hydrogen_profiles(self):
        original = json.loads((self.source_root / 'routing.example.json').read_text())
        routing_path = self.dest_root / 'agent-framework/routing.json'
        routing_path.parent.mkdir(parents=True, exist_ok=True)
        for version in (11, 12, 13):
            old_chain = (V13_ACTIVITY_DEFAULTS if version == 13 else
                         V12_ACTIVITY_DEFAULTS)['implementation']
            for customization in (
                {'enabled': False},
                {'model': 'operator-hydrogen'},
                {'effort': 'high'},
                {'provider': 'openai', 'model': 'operator-model'},
            ):
                with self.subTest(version=version, customization=customization):
                    config = json.loads(json.dumps(original))
                    config['version'] = version
                    historical_gemini(config)
                    config['profiles']['gemini-hydrogen'].update(customization)
                    saved_profile = dict(config['profiles']['gemini-hydrogen'])
                    if version < 12:
                        config.pop('activities')
                    else:
                        config['activities'] = json.loads(json.dumps(
                            V13_ACTIVITY_DEFAULTS if version == 13 else V12_ACTIVITY_DEFAULTS))
                    routing_path.write_text(json.dumps(config), encoding='utf-8')
                    upgraded = resolve_routing(self.source_root, self.dest_root)
                    self.assertEqual(upgraded['activities']['implementation'], without_retired(old_chain))
                    self.assertEqual(upgraded['profiles']['gemini-hydrogen'], saved_profile)

    def test_v14_missing_implementation_chain_preserves_custom_flash_selection(self):
        original = json.loads((self.source_root / 'routing.example.json').read_text())
        routing_path = self.dest_root / 'agent-framework/routing.json'
        routing_path.parent.mkdir(parents=True, exist_ok=True)
        for version in (11, 12, 13, 14, 15, 16, 17):
            with self.subTest(version=version):
                config = json.loads(json.dumps(original))
                config['version'] = version
                historical_gemini(config)
                config['profiles'].pop('gemini-hydrogen')
                config['profiles']['gemini-flash']['model'] = 'operator-flash'
                config['activities'].pop('implementation')
                routing_path.write_text(json.dumps(config), encoding='utf-8')
                upgraded = resolve_routing(self.source_root, self.dest_root)
                expected = (V13_ACTIVITY_DEFAULTS if version == 13 else
                            V12_ACTIVITY_DEFAULTS)['implementation']
                if version in (15, 16):
                    expected = V16_ACTIVITY_DEFAULTS['implementation'][1:]
                elif version >= 17:
                    expected = V17_ACTIVITY_DEFAULTS['implementation'][1:]
                self.assertEqual(upgraded['activities']['implementation'], renamed([p for p in expected if p != 'gemini-argon']))
                self.assertEqual(upgraded['profiles']['gemini-flash']['model'], 'operator-flash')

    def test_version_and_host_exact_defaults_and_cross_version_choices(self):
        original = json.loads((self.source_root / 'routing.example.json').read_text())
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        for claude_host in (False, True):
            overlay = REPO_ROOT / 'claude/routing.overlay.json' if claude_host else None
            fresh = resolve_routing(self.source_root, self.test_dir / 'fresh', routing_overlay=overlay)
            previous = CLAUDE_PRE_HYDROGEN_DEFAULTS if claude_host else V12_ACTIVITY_DEFAULTS
            accumulated = CLAUDE_PRE_HYDROGEN_DEFAULTS if claude_host else V13_ACTIVITY_DEFAULTS
            for version in (11, 12, 13, 14, 15, 16, 17):
                packaged = json.loads(json.dumps(accumulated if version == 13 else previous))
                if version == 14:
                    packaged['implementation'].insert(0, 'gemini-hydrogen')
                if version == 15:
                    packaged = CLAUDE_V15_ACTIVITY_DEFAULTS if claude_host else V15_ACTIVITY_DEFAULTS
                elif version == 16:
                    packaged = CLAUDE_V16_ACTIVITY_DEFAULTS if claude_host else V16_ACTIVITY_DEFAULTS
                elif version == 17:
                    packaged = CLAUDE_V17_ACTIVITY_DEFAULTS if claude_host else V17_ACTIVITY_DEFAULTS
                for custom in (False, True):
                    with self.subTest(host=claude_host, version=version, custom=custom):
                        config = json.loads(json.dumps(original))
                        config['version'] = version
                        historical_gemini(config)
                        config['activities'] = json.loads(json.dumps(packaged))
                        if custom:
                            # Valid defaults from a different version are choices.
                            config['activities']['implementation'] = (
                                previous['implementation'] if version in (13, 14, 15, 16, 17) and not (claude_host and version == 13)
                                else V13_ACTIVITY_DEFAULTS['implementation'])
                        expected = (without_retired(config['activities']['implementation']) if custom
                                    else fresh['activities']['implementation'])
                        path.write_text(json.dumps(config))
                        result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                        self.assertEqual(result['activities']['implementation'], expected)
                        if not custom:
                            self.assertEqual(result['activities'], fresh['activities'])
                        path.write_text(json.dumps(result))
                        self.assertEqual(resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay), result)

    def test_missing_chain_custom_flash_and_legacy_pin_for_each_host_and_version(self):
        original = json.loads((self.source_root / 'routing.example.json').read_text())
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        for claude_host in (False, True):
            overlay = REPO_ROOT / 'claude/routing.overlay.json' if claude_host else None
            for version in (11, 12, 13, 14, 15, 16, 17, 99):
                for customization in ('model', 'effort', 'provider', 'legacy', 'other_profile'):
                    with self.subTest(host=claude_host, version=version, customization=customization):
                        config = json.loads(json.dumps(original))
                        config['version'] = version
                        historical_gemini(config)
                        config['activities'] = {name: ['openai-sol'] for name in original['activities']
                                                if name != 'implementation'}
                        if customization == 'other_profile':
                            config['profiles']['muse-wonder']['model'] = 'operator-wonder'
                        elif customization == 'legacy':
                            config['providers']['gemini']['model'] = 'operator-legacy'
                            if version < 12:
                                config['profiles'].pop('gemini-flash')
                        elif customization == 'provider':
                            config['profiles']['gemini-flash'].update(provider='openai', model='operator-model')
                        else:
                            config['profiles']['gemini-flash'][customization] = (
                                'operator-flash' if customization == 'model' else 'high')
                        path.write_text(json.dumps(config))
                        result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                        self.assertNotIn('gemini-hydrogen', result['activities']['implementation'])
                        self.assertNotIn('gemini-helium-high', result['activities']['implementation'])
                        repurposed = customization in ('model', 'provider') or (version < 12 and customization == 'legacy')
                        if repurposed:
                            self.assertEqual(result['activities']['implementation'][0], 'gemini-flash')
                            expected = ('operator-legacy' if customization == 'legacy'
                                        else config['profiles']['gemini-flash']['model'])
                            self.assertEqual(result['profiles']['gemini-flash']['model'], expected)
                        else:
                            self.assertNotIn('gemini-flash', result['activities']['implementation'])
                            if version < 19:
                                self.assertNotIn('gemini-flash', result['profiles'])
                            else:
                                self.assertEqual(result['profiles']['gemini-flash'], config['profiles']['gemini-flash'])
                        path.write_text(json.dumps(result))
                        self.assertEqual(resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay), result)

    def test_missing_chains_filter_disabled_profiles_or_remain_omitted(self):
        original = json.loads((self.source_root / 'routing.example.json').read_text())
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        for claude_host in (False, True):
            overlay = REPO_ROOT / 'claude/routing.overlay.json' if claude_host else None
            for version in (11, 12, 13, 14, 15, 16, 17, 18, 99):
                for all_disabled in (False, True):
                    with self.subTest(host=claude_host, version=version, all_disabled=all_disabled):
                        config = json.loads(json.dumps(original))
                        config['version'] = version
                        historical_gemini(config)
                        config['activities'] = {} if all_disabled else {
                            name: ['openai-sol'] for name in original['activities'] if name != 'implementation'}
                        for name, profile in config['profiles'].items():
                            if all_disabled or name in ('gemini-flash', 'gemini-hydrogen'):
                                profile['enabled'] = False
                        path.write_text(json.dumps(config))
                        result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                        if all_disabled:
                            self.assertEqual(result['activities'], {})
                        else:
                            self.assertNotIn('gemini-flash', result['activities']['implementation'])
                            self.assertNotIn('gemini-hydrogen', result['activities']['implementation'])
                            self.assertNotIn('gemini-helium-high', result['activities']['implementation'])
                            self.assertFalse(result['profiles']['gemini-hydrogen']['enabled'])
                            if version < 19:
                                self.assertNotIn('gemini-flash', result['profiles'])
                            else:
                                self.assertFalse(result['profiles']['gemini-flash']['enabled'])
                        path.write_text(json.dumps(result))
                        self.assertEqual(resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay), result)

    def test_v14_migration_preserves_operator_choices_and_quota_and_is_idempotent(self):
        """Migration preserves custom chains, pins, profiles, disabled flags, future versions, and quota bytes."""
        install_framework(str(self.dest_root), source=str(self.source_root))
        routing_path = self.dest_root / "agent-framework/routing.json"
        quota_path = self.dest_root / "agent-framework/state/gemini-quota.json"
        quota_path.parent.mkdir(parents=True, exist_ok=True)
        quota_bytes = b'{"retry_at":4102444800,"observed_at":"2026-11-16T18:00:00Z","reason":"operator"}'
        quota_path.write_bytes(quota_bytes)

        # 1. Custom implementation order
        config = json.loads(routing_path.read_text(encoding="utf-8"))
        config["version"] = 12
        historical_gemini(config)
        config["activities"]["implementation"] = ["muse-wonder", "gemini-flash", "claude-sonnet"]
        config["profiles"].pop("gemini-hydrogen", None)
        routing_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded["activities"]["implementation"],
                         ["muse-wonder", "claude-sonnet"])
        self.assertIn("gemini-hydrogen", upgraded["profiles"])
        self.assertEqual(quota_path.read_bytes(), quota_bytes)

        # 2. Omitted Gemini in implementation
        config["version"] = 12
        config["activities"]["implementation"] = ["muse-wonder", "claude-sonnet", "openai-sol"]
        config["profiles"].pop("gemini-hydrogen", None)
        routing_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded["activities"]["implementation"],
                         ["muse-wonder", "claude-sonnet", "openai-astra-medium"])
        self.assertEqual(quota_path.read_bytes(), quota_bytes)

        # 3. Custom Flash profile
        config["version"] = 12
        config["activities"]["implementation"] = [
            "gemini-flash", "muse-wonder", "claude-sonnet", "openai-sol"
        ]
        config["profiles"]["gemini-flash"]["model"] = "gemini-3.8-flash-custom"
        config["profiles"].pop("gemini-hydrogen", None)
        routing_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded["profiles"]["gemini-flash"]["model"], "gemini-3.8-flash-custom")
        self.assertEqual(upgraded["activities"]["implementation"], [
            "gemini-flash", "muse-wonder", "claude-sonnet", "openai-astra-medium"
        ])
        self.assertEqual(quota_path.read_bytes(), quota_bytes)

        # 4. Custom legacy provider pin (v12 and pre-v12)
        config["version"] = 12
        config["profiles"]["gemini-flash"]["model"] = "gemini-3.8-flash-medium"
        config["providers"]["gemini"]["model"] = "gemini-custom-pin"
        config["profiles"].pop("gemini-hydrogen", None)
        routing_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded["providers"]["gemini"]["model"], "gemini-custom-pin")
        self.assertEqual(upgraded["activities"]["implementation"], [
            "muse-wonder", "claude-sonnet", "openai-astra-medium"
        ])

        # Pre-v12 custom provider pin preserves custom model in gemini-flash, does not promote hydrogen
        v4_data = {
            "version": 4,
            "providers": {
                "gemini": {"executable": "agy", "model": "gemini-custom-v4", "timeout_seconds": 3600},
                "claude": {"executable": "claude", "model": "claude-opus-5-6", "effort": "medium"},
                "muse": {"executable": "muse", "model": "muse-wonder-1.0", "effort": "medium"},
                "openai": {"executable": "codex", "model": "gpt-6.1-sol", "effort": "medium"}
            }
        }
        routing_path.write_text(json.dumps(v4_data, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded_v4 = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded_v4["profiles"]["gemini-flash"]["model"], "gemini-custom-v4")
        self.assertEqual(upgraded_v4["activities"]["implementation"], [
            "gemini-flash", "muse-wonder", "claude-sonnet", "openai-astra-medium"
        ])

        # 5. Custom Hydrogen profile contents retained
        config = json.loads(routing_path.read_text(encoding="utf-8"))
        config["version"] = 12
        config["profiles"]["gemini-hydrogen"] = {
            "provider": "gemini",
            "model": "gemini-custom-hydrogen-model",
            "effort": "high"
        }
        routing_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded["profiles"]["gemini-hydrogen"]["model"], "gemini-custom-hydrogen-model")
        self.assertEqual(upgraded["profiles"]["gemini-hydrogen"]["effort"], "high")

        # 6. Disabled provider preserved
        config = json.loads(routing_path.read_text(encoding="utf-8"))
        config["providers"]["gemini"]["enabled"] = False
        routing_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        upgraded = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertIs(upgraded["providers"]["gemini"]["enabled"], False)

        # 7. Repeat v14 install with later operator edits is idempotent
        config = json.loads(routing_path.read_text(encoding="utf-8"))
        config["version"] = 14
        config["activities"]["implementation"] = ["openai-sol", "gemini-hydrogen"]
        routing_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        first_bytes = routing_path.read_bytes()
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        self.assertEqual(routing_path.read_bytes(), first_bytes)
        reinstalled = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(reinstalled["activities"]["implementation"], ["openai-astra-medium", "gemini-hydrogen"])

        # 8. Future version preserved
        config = json.loads(routing_path.read_text(encoding="utf-8"))
        config["version"] = 99
        routing_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        install_framework(str(self.dest_root), source=str(self.source_root), refresh_routing=False)
        future = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(future.get("version"), 99)
        self.assertEqual(quota_path.read_bytes(), quota_bytes)

    def test_v19_upgrade_from_v11_through_v18_on_both_hosts_and_idempotence(self):
        """Stock v11–v18 installs on both hosts upgrade to v19 and preserve quota state."""
        if not (self.source_root / "claude").exists():
            shutil.copytree(REPO_ROOT / "claude", self.source_root / "claude")
        for host in ("codex", "claude"):
            claude_host = host == "claude"
            overlay = REPO_ROOT / "claude/routing.overlay.json" if claude_host else None
            fresh = resolve_routing(self.source_root, self.test_dir / f"fresh_{host}", routing_overlay=overlay)
            previous = CLAUDE_PRE_HYDROGEN_DEFAULTS if claude_host else V12_ACTIVITY_DEFAULTS
            v13 = {**previous, "structured_thinking": V13_ACTIVITY_DEFAULTS["structured_thinking"]} if claude_host else V13_ACTIVITY_DEFAULTS
            v14 = json.loads(json.dumps(previous))
            v14["implementation"] = ["gemini-hydrogen", *v14["implementation"]]
            snapshots = {
                11: None,  # Legacy installs saved provider pins without an activity registry.
                12: previous,
                13: v13,
                14: v14,
                15: CLAUDE_V15_ACTIVITY_DEFAULTS if claude_host else V15_ACTIVITY_DEFAULTS,
                16: CLAUDE_V16_ACTIVITY_DEFAULTS if claude_host else V16_ACTIVITY_DEFAULTS,
                17: CLAUDE_V17_ACTIVITY_DEFAULTS if claude_host else V17_ACTIVITY_DEFAULTS,
                18: CLAUDE_V18_ACTIVITY_DEFAULTS if claude_host else V18_ACTIVITY_DEFAULTS,
            }
            for version, stock_activities in snapshots.items():
                with self.subTest(host=host, version=version):
                    root = self.test_dir / f"upgrade_{host}_v{version}"
                    kwargs = ({"host": "claude", "claude_home": str(root)} if claude_host
                              else {"codex_home": str(root)})
                    path = root / "agent-framework/routing.json"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    saved = json.loads(json.dumps(fresh))
                    saved["version"] = version
                    historical_gemini(saved)
                    if version < 18:
                        for profile in ("gemini-helium", "gemini-helium-high"):
                            saved["profiles"].pop(profile)
                    if version < 17:
                        for profile in ("gemini-neon", "gemini-neon-high", "gemini-neon-orchestrator"):
                            saved["profiles"].pop(profile)
                    if version < 13 and not claude_host:
                        for name in ("agy-opus", "agy-opus-high", "agy-sonnet", "agy-sonnet-high",
                                     "gemini-argon", "gemini-argon-high"):
                            saved["profiles"].pop(name, None)
                    if version < 16:
                        saved["profiles"].pop("gemini-hydrogen-high", None)
                    if stock_activities is None:
                        del saved["profiles"], saved["activities"]
                    else:
                        saved["activities"] = json.loads(json.dumps(stock_activities))
                    path.write_text(json.dumps(saved), encoding="utf-8")
                    state = path.parent / "state"
                    state.mkdir(exist_ok=True)
                    quota_path = state / "gemini-flash-quota.json"
                    quota_bytes = b'{"model":"gemini-4-neon-medium","retry_at":4070908800}\r\n'
                    quota_path.write_bytes(quota_bytes)

                    with mock.patch("builtins.print"):
                        install_framework(source=str(self.source_root), **kwargs)
                    upgraded = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(upgraded["version"], 20)
                    # Saved v18 chains keep their order; older stock chains take today's.
                    self.assertEqual(upgraded["activities"], fresh["activities"] if version < 18 else {
                        name: without_retired(chain) for name, chain in stock_activities.items()})
                    self.assertEqual(upgraded["profiles"], fresh["profiles"])
                    self.assertEqual(upgraded["providers"]["gemini"]["model"], "gemini-4-hydrogen-medium")
                    self.assertNotIn("effort", upgraded["profiles"]["gemini-neon-orchestrator"])
                    self.assertEqual(quota_path.read_bytes(), quota_bytes)

                    first_bytes = path.read_bytes()
                    with mock.patch("builtins.print"):
                        install_framework(source=str(self.source_root), **kwargs)
                    self.assertEqual(path.read_bytes(), first_bytes)

    def test_v19_filters_retired_models_without_reordering_operator_choices(self):
        for overlay, stock in ((None, V18_ACTIVITY_DEFAULTS),
                               (REPO_ROOT / "claude/routing.overlay.json", CLAUDE_V18_ACTIVITY_DEFAULTS)):
            for version, legacy_model in ((18, "gemini-4-argon-low"), (18, "operator-pin"),
                                          (99, "gemini-4-argon-low")):
                with self.subTest(overlay=overlay, version=version, model=legacy_model):
                    path = self.dest_root / "agent-framework/routing.json"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    saved = resolve_routing(self.source_root, self.test_dir / "fresh", routing_overlay=overlay)
                    saved["version"] = version
                    historical_gemini(saved)
                    saved.update(version=version, activities=dict(stock))
                    saved["providers"]["gemini"].update(model=legacy_model, effort="low",
                                                        timeout_seconds=1777, operator_setting="keep")
                    profiles = saved["profiles"]
                    if version == 99:
                        # A newer file already has every current profile.
                        profiles.update({name: value for name, value in upgraded_profiles({}).items()})
                    profiles["gemini-flash"] = {"provider": "gemini", "model": "operator-flash"}
                    profiles["gemini-argon-high"] = {"provider": "openai", "model": "operator-sol"}
                    profiles["gemini-helium"]["model"] = "operator-helium"
                    profiles["unused-choice"] = {"provider": "gemini", "model": "gemini-4-neon-medium",
                                                 "enabled": False}
                    retired_aliases = {
                        "backup": "gemini-4-argon",
                        "writer-low": "gemini-3.8-flash-low",
                        "rapid": "gemini-3.8-flash",
                        "gemini-helium-high": "gemini-4-argon-high",
                    }
                    for alias, model in retired_aliases.items():
                        profiles[alias] = {"provider": "gemini", "model": model}
                    saved["activities"]["testing"] = ["backup", "muse-wonder", "gemini-flash",
                                                      "rapid", "writer-low", "openai-sol"]
                    if version == 18:
                        # Some saved chains still name stock profiles that have already been removed.
                        del profiles["gemini-flash-high"]
                        del profiles["gemini-argon"]
                    path.write_text(json.dumps(saved), encoding="utf-8")
                    result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                    if version == 99:
                        self.assertEqual(result, saved)
                    else:
                        removed = {*retired_aliases, "gemini-flash-high", "gemini-argon"}
                        self.assertEqual(result["version"], 20)
                        self.assertEqual(result["profiles"], upgraded_profiles({
                            name: value for name, value in profiles.items() if name not in removed}))
                        self.assertEqual(result["activities"], {
                            name: renamed([profile for profile in chain if profile not in removed])
                            for name, chain in saved["activities"].items()
                        })
                        expected_model = "gemini-4-hydrogen-medium" if legacy_model != "operator-pin" else legacy_model
                        self.assertEqual(result["providers"]["gemini"], {
                            **saved["providers"]["gemini"], "model": expected_model,
                        })
                    path.write_text(json.dumps(result), encoding="utf-8")
                    self.assertEqual(resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay), result)
                    if version == 18:
                        del result["activities"]["documentation"]
                        path.write_text(json.dumps(result), encoding="utf-8")
                        restored = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                        # Do not activate the custom Helium profile or repurposed Flash name.
                        result["activities"]["documentation"] = without_retired(
                            [p for p in stock["documentation"] if p != "gemini-helium"])
                        self.assertEqual(restored, result)

    def test_missing_implementation_uses_effective_pin_after_retirement(self):
        path = self.dest_root / "agent-framework/routing.json"
        path.parent.mkdir(parents=True)
        for overlay in (None, REPO_ROOT / "claude/routing.overlay.json"):
            fresh = resolve_routing(self.source_root, self.test_dir / "fresh", routing_overlay=overlay)
            for version in (11, 17, 18, 19, 20):
                for model, effort in (("gemini-3.8-flash-high", "high"),
                                      ("gemini-3.8-flash-medium", "high"),
                                      ("gemini-4-argon-low", "low"),
                                      ("gemini-4-hydrogen-medium", "medium")):
                    if version >= 19 and model != "gemini-4-hydrogen-medium":
                        continue
                    with self.subTest(host=overlay, version=version, model=model, effort=effort):
                        saved = json.loads(json.dumps(fresh))
                        saved["version"] = version
                        if 12 <= version < 19:
                            historical_gemini(saved)
                        saved["providers"]["gemini"].update(model=model, effort=effort)
                        del saved["activities"]["implementation"]
                        path.write_text(json.dumps(saved), encoding="utf-8")
                        result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                        self.assertEqual(result["activities"], fresh["activities"])
                        self.assertEqual(result["profiles"], fresh["profiles"])
                        self.assertEqual(result["providers"]["gemini"]["model"], "gemini-4-hydrogen-medium")
                        self.assertEqual(result["providers"]["gemini"]["effort"], effort)
                        path.write_text(json.dumps(result), encoding="utf-8")
                        self.assertEqual(resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay), result)

    def test_v19_retirement_preflight_rejects_exhausted_or_invalid_chains(self):
        install_framework(str(self.dest_root), source=str(self.source_root))
        path = self.dest_root / "agent-framework/routing.json"
        manifest = path.parent / "install-manifest.json"
        manifest_bytes = manifest.read_bytes()
        fresh = path.read_text(encoding="utf-8")
        for chain, error in (
            (["gone", "gemini-flash-high"], r"Activity planning only references retired Gemini profiles.*activities.planning"),
            (["gone", "gone", "openai-sol"], "Activity planning requires a nonempty chain without duplicates"),
            (["gone", "disabled"], "Activity planning references unknown or disabled profile"),
            (["gone", "missing"], "Activity planning references unknown or disabled profile"),
        ):
            with self.subTest(chain=chain):
                saved = json.loads(fresh)
                saved["version"] = 18
                saved["profiles"]["gone"] = {"provider": "gemini", "model": "gemini-4-argon-medium"}
                saved["profiles"]["disabled"] = {"provider": "openai", "model": "operator-sol", "enabled": False}
                saved["activities"]["planning"] = chain
                path.write_text(json.dumps(saved), encoding="utf-8")
                before = path.read_bytes()
                with self.assertRaisesRegex(PreflightError, error):
                    install_framework(str(self.dest_root), source=str(self.source_root))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(manifest.read_bytes(), manifest_bytes)

        saved["profiles"]["gone"]["enabled"] = "false"
        saved["activities"]["planning"] = ["gone", "openai-sol"]
        path.write_text(json.dumps(saved), encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaisesRegex(PreflightError, "Invalid enabled flag in profile gone"):
            install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(manifest.read_bytes(), manifest_bytes)

    def test_v18_preserves_custom_and_disabled_helium_for_saved_and_missing_chains(self):
        path = self.dest_root / "agent-framework/routing.json"
        path.parent.mkdir(parents=True)
        for overlay, v16, v17 in (
            (None, V16_ACTIVITY_DEFAULTS, V17_ACTIVITY_DEFAULTS),
            (REPO_ROOT / "claude/routing.overlay.json", CLAUDE_V16_ACTIVITY_DEFAULTS,
             CLAUDE_V17_ACTIVITY_DEFAULTS),
        ):
            fresh = resolve_routing(self.source_root, self.test_dir / "fresh", routing_overlay=overlay)
            for profile in ("gemini-helium", "gemini-helium-high"):
                affected = [name for name, chain in fresh["activities"].items() if profile in chain]
                expected = {**fresh["activities"], **{name: without_retired(v17[name]) for name in affected}}
                for customization in ({"model": "operator-helium"}, {"enabled": False}):
                    for version, snapshot in ((16, v16), (17, v17)):
                        for missing in (False, True):
                            with self.subTest(overlay=overlay, profile=profile, customization=customization,
                                              version=version, missing=missing):
                                saved = json.loads(json.dumps(fresh))
                                saved["version"] = version
                                saved["providers"]["gemini"]["model"] = "gemini-3.8-flash-medium"
                                saved["activities"] = {name: chain for name, chain in snapshot.items()
                                                       if not missing or name not in affected}
                                saved["profiles"][profile].update(customization)
                                path.write_text(json.dumps(saved), encoding="utf-8")

                                upgraded = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                                self.assertEqual(upgraded["version"], 20)
                                self.assertEqual(upgraded["activities"], expected)
                                self.assertEqual(upgraded["profiles"], saved["profiles"])
                                path.write_text(json.dumps(upgraded), encoding="utf-8")
                                self.assertEqual(resolve_routing(self.source_root, self.dest_root,
                                                                 routing_overlay=overlay), upgraded)

    def test_v18_upgrade_preserves_v17_priorities_and_legacy_pin_alongside_stock_upgrades(self):
        path = self.dest_root / "agent-framework/routing.json"
        path.parent.mkdir(parents=True)
        for overlay, v17 in ((None, V17_ACTIVITY_DEFAULTS),
                             (REPO_ROOT / "claude/routing.overlay.json", CLAUDE_V17_ACTIVITY_DEFAULTS)):
            fresh = resolve_routing(self.source_root, self.test_dir / "fresh", routing_overlay=overlay)
            with self.subTest(overlay=overlay):
                saved = json.loads(json.dumps(fresh))
                saved.update(version=17, activities=dict(v17))
                saved["providers"]["gemini"]["model"] = "gemini-3.8-flash-medium"
                saved["activities"]["exploration"] = list(reversed(v17["exploration"]))
                saved["profiles"]["gemini-hydrogen"]["model"] = "operator-hydrogen"
                saved["providers"]["gemini"]["effort"] = "low"
                path.write_text(json.dumps(saved), encoding="utf-8")

                upgraded = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                self.assertEqual(upgraded["version"], 20)
                # The customized Hydrogen profile protects every chain that used it.
                protected = {name for name, chain in v17.items() if "gemini-hydrogen" in chain} | {"exploration"}
                self.assertEqual(upgraded["activities"], {
                    name: without_retired(chain) if name in protected else fresh["activities"][name]
                    for name, chain in saved["activities"].items()})
                self.assertEqual(upgraded["profiles"], saved["profiles"])
                self.assertEqual(upgraded["providers"]["gemini"], {
                    **saved["providers"]["gemini"], "model": "gemini-4-hydrogen-medium",
                })

                # On the same saved policy a legacy pin prevents only the implementation upgrade.
                saved["profiles"]["gemini-hydrogen"] = fresh["profiles"]["gemini-hydrogen"]
                path.write_text(json.dumps(saved), encoding="utf-8")
                upgraded = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                self.assertEqual(upgraded["activities"], {
                    **fresh["activities"],
                    "exploration": without_retired(saved["activities"]["exploration"]),
                    "implementation": without_retired(v17["implementation"]),
                })

    def test_v20_moves_untouched_openai_routes_and_keeps_customized_ones(self):
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True)
        source = json.loads((self.source_root / 'routing.example.json').read_text(encoding='utf-8'))
        for version in (18, 19):
            with self.subTest(version=version):
                saved = json.loads(json.dumps(source))
                saved['version'] = version
                historical_openai(saved)
                saved['profiles']['openai-luna']['model'] = 'operator-luna'
                saved['activities'] = {**saved['activities'],
                                       'planning': ['openai-sol', 'openai-sol-high', 'openai-astra', 'claude-opus'],
                                       'verification': ['openai-luna', 'claude-haiku']}
                path.write_text(json.dumps(saved), encoding='utf-8')
                result = resolve_routing(self.source_root, self.dest_root)
                self.assertEqual(result['activities']['planning'],
                                 ['openai-astra-medium', 'openai-astra', 'claude-opus'])
                self.assertEqual(result['activities']['verification'], ['openai-luna', 'claude-haiku'])
                self.assertEqual(result['profiles']['openai-luna']['model'], 'operator-luna')
                self.assertNotIn('openai-sol', result['profiles'])
                self.assertEqual(result['profiles']['openai-astra'], source['profiles']['openai-astra'])
                self.assertEqual(result['providers']['openai']['model'], 'gpt-6.3-astra')
                path.write_text(json.dumps(result), encoding='utf-8')
                self.assertEqual(resolve_routing(self.source_root, self.dest_root), result)

    def test_v20_current_file_keeps_operator_profiles_that_reuse_old_names(self):
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True)
        saved = resolve_routing(self.source_root, self.test_dir / 'fresh')
        saved['profiles']['openai-sol'] = dict(RETIRED_OPENAI_PROFILES['openai-sol'])
        saved['activities']['planning'] = ['openai-sol', 'claude-opus']
        path.write_text(json.dumps(saved), encoding='utf-8')
        self.assertEqual(resolve_routing(self.source_root, self.dest_root), saved)

    def test_muse_billing_and_priority_settings_are_never_added_to_a_saved_config(self):
        fresh = resolve_routing(self.source_root, self.test_dir / 'fresh')
        self.assertEqual((fresh['providers']['muse']['auth_mode'], fresh['providers']['muse']['last_resort']),
                         ('api', True))
        for chain in fresh['activities'].values():
            muse = [fresh['profiles'][name]['provider'] == 'muse' for name in chain]
            self.assertEqual(muse, sorted(muse))
        path = self.dest_root / 'agent-framework/routing.json'
        path.parent.mkdir(parents=True)
        for version in (12, 19, 20):
            with self.subTest(version=version):
                saved = json.loads(json.dumps(fresh))
                saved['version'] = version
                for key in ('auth_mode', 'last_resort'):
                    saved['providers']['muse'].pop(key)
                path.write_text(json.dumps(saved), encoding='utf-8')
                muse = resolve_routing(self.source_root, self.dest_root)['providers']['muse']
                self.assertNotIn('auth_mode', muse)
                self.assertNotIn('last_resort', muse)
        for version in (8, 9, 19, 20):
            with self.subTest(version=version, muse='absent'):
                saved = json.loads(json.dumps(fresh))
                saved['version'] = version
                saved['providers'].pop('muse')
                path.write_text(json.dumps(saved), encoding='utf-8')
                muse = resolve_routing(self.source_root, self.dest_root)['providers']['muse']
                self.assertEqual(muse['model'], fresh['providers']['muse']['model'])
                self.assertNotIn('auth_mode', muse)
                self.assertNotIn('last_resort', muse)

    def test_v17_migration_compares_effective_model_efforts(self):
        source = self.source_root / 'routing.example.json'
        original = source.read_bytes()
        target = self.dest_root / 'agent-framework/routing.json'
        target.parent.mkdir(parents=True, exist_ok=True)
        for profile, activity in (('openai-astra-medium', 'planning'),
                                  ('gemini-neon-orchestrator', 'implementation_complex')):
            with self.subTest(profile=profile):
                packaged = json.loads(original)
                saved = json.loads(original)
                saved.update(version=16, activities=V16_ACTIVITY_DEFAULTS)
                historical_gemini(saved)
                if profile == 'openai-astra-medium':
                    packaged['profiles'][profile].pop('effort')
                else:
                    saved['profiles'][profile]['effort'] = None
                source.write_text(json.dumps(packaged), encoding='utf-8')
                target.write_text(json.dumps(saved), encoding='utf-8')
                upgraded = resolve_routing(self.source_root, self.dest_root)
                self.assertEqual(upgraded['activities'][activity], packaged['activities'][activity])
                self.assertEqual(upgraded['profiles'][profile],
                                 saved['profiles'].get(profile, packaged['profiles'][profile]))

    def test_v17_scoped_custom_or_disabled_neon_and_unused_candidate_preservation(self):
        """Customized/disabled Neon profiles block only activities that add them and never activate on missing chains."""
        for claude_host in (False, True):
            overlay = REPO_ROOT / "claude/routing.overlay.json" if claude_host else None
            fresh = resolve_routing(self.source_root, self.test_dir / f"fresh_scoped_{claude_host}", routing_overlay=overlay)
            v16_defaults = CLAUDE_V16_ACTIVITY_DEFAULTS if claude_host else V16_ACTIVITY_DEFAULTS
            for neon_profile, customization in (
                ("gemini-neon", {"model": "operator-neon"}),
                ("gemini-neon", {"enabled": False}),
                ("gemini-neon-high", {"effort": "low"}),
                ("gemini-neon-high", {"enabled": False}),
                ("gemini-neon-orchestrator", {"provider": "openai", "model": "operator-orch", "effort": "medium"}),
                ("gemini-neon-orchestrator", {"enabled": False}),
            ):
                for missing in (False, True):
                    with self.subTest(claude_host=claude_host, neon=neon_profile,
                                      customization=customization, missing=missing):
                        path = self.dest_root / "agent-framework/routing.json"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        config = json.loads(json.dumps(fresh))
                        config["version"] = 16
                        config["providers"]["gemini"]["model"] = "gemini-3.8-flash-medium"
                        config["activities"] = {} if missing else json.loads(json.dumps(v16_defaults))
                        config["profiles"][neon_profile].update(customization)
                        if neon_profile == "gemini-neon-orchestrator" and "model" in customization:
                            config["profiles"][neon_profile] = dict(customization)
                        # Unused new candidate outside any chain remains disabled/untouched.
                        config["profiles"]["unused-candidate"] = {
                            "provider": "gemini", "model": "gemini-4-neon-medium", "effort": "low", "enabled": False
                        }
                        saved_profile = dict(config["profiles"][neon_profile])
                        path.write_text(json.dumps(config), encoding="utf-8")

                        result = resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay)
                        self.assertEqual(result["version"], 20)
                        self.assertEqual(result["profiles"][neon_profile], saved_profile)
                        self.assertEqual(result["profiles"]["unused-candidate"], config["profiles"]["unused-candidate"])
                        for activity, fresh_chain in fresh["activities"].items():
                            if neon_profile in fresh_chain:
                                self.assertNotIn(neon_profile, result["activities"][activity])
                                if not missing:
                                    self.assertEqual(result["activities"][activity], without_retired(v16_defaults[activity]))
                            else:
                                self.assertEqual(result["activities"][activity], fresh_chain)
                        path.write_text(json.dumps(result), encoding="utf-8")
                        self.assertEqual(resolve_routing(self.source_root, self.dest_root, routing_overlay=overlay), result)

        # Orchestrator profile carrying an explicit effort is rejected before writes.
        path = self.dest_root / "agent-framework/routing.json"
        fresh = resolve_routing(self.source_root, self.test_dir / "fresh_bad_orch")
        bad = json.loads(json.dumps(fresh))
        bad["profiles"]["gemini-neon-orchestrator"]["effort"] = "medium"
        path.write_text(json.dumps(bad), encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaises(PreflightError):
            resolve_routing(self.source_root, self.dest_root)
        self.assertEqual(path.read_bytes(), before)

    def test_v17_pilot_and_custom_chains_preserved_alongside_stock_upgrades(self):
        """Pilot exploration and custom-ordered chains survive v16->v17 while stock v16 chains upgrade."""
        fresh = resolve_routing(self.source_root, self.test_dir / "fresh_pilot")
        path = self.dest_root / "agent-framework/routing.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        config = json.loads(json.dumps(fresh))
        config["version"] = 16
        config["activities"] = json.loads(json.dumps(V16_ACTIVITY_DEFAULTS))
        historical_gemini(config)
        pilot_exploration = [
            "mercury-explorer", "openai-luna", "claude-haiku",
            "gemini-hydrogen", "gemini-flash", "muse-wonder"
        ]
        custom_planning = ["claude-opus", "openai-sol", "gemini-flash-high"]
        config["activities"]["exploration"] = list(pilot_exploration)
        config["activities"]["planning"] = list(custom_planning)
        path.write_text(json.dumps(config), encoding="utf-8")

        install_framework(str(self.dest_root), source=str(self.source_root))
        upgraded = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(upgraded["version"], 20)
        self.assertEqual(upgraded["activities"]["exploration"], without_retired(pilot_exploration))
        self.assertEqual(upgraded["activities"]["planning"], without_retired(custom_planning))
        for activity, expected in fresh["activities"].items():
            if activity not in ("exploration", "planning"):
                self.assertEqual(upgraded["activities"][activity], expected)

        before = path.read_bytes()
        install_framework(str(self.dest_root), source=str(self.source_root))
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
