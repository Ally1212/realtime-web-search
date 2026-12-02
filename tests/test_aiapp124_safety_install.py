import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.install_aiapp124_safety import NAMES, SLICES, file_hash, install, replace_file


class SafetyInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release, self.target = self.root / 'release', self.root / 'target'
        self.release.mkdir()
        self.target.mkdir()
        (self.release / 'candidate').mkdir()
        entries = []
        for name in NAMES:
            (self.target / name).write_text('value = 1\n')
            (self.release / 'candidate' / name).write_text('value = 2\n')
            entries.append(dict(name=name, before_sha256=file_hash(self.target / name),
                                after_sha256=file_hash(self.release / 'candidate' / name)))
        (self.release / 'manifest.json').write_text(json.dumps(dict(release_id='test', files=entries)))

    def test_default_preflight_is_read_only(self):
        self.assertFalse(install(self.release, self.target)['mutated'])
        self.assertFalse((self.release / 'backup').exists())
        self.assertEqual((self.target / NAMES[0]).read_text(), 'value = 1\n')

    def test_install_and_rollback_verify_every_file(self):
        self.assertEqual(install(self.release, self.target, apply=True)['status'], 'installed')
        for name in NAMES:
            self.assertEqual((self.target / name).read_text(), 'value = 2\n')
        self.assertEqual(install(self.release, self.target, apply=True, rollback=True)['status'], 'rolled_back')
        for name in NAMES:
            self.assertEqual((self.target / name).read_text(), 'value = 1\n')

    def test_changed_live_or_candidate_refuses_before_backup(self):
        for path in (self.target / NAMES[0], self.release / 'candidate' / NAMES[0]):
            with self.subTest(path=path):
                original = path.read_text()
                path.write_text('foreign = 1\n')
                with self.assertRaises(ValueError):
                    install(self.release, self.target, apply=True)
                self.assertFalse((self.release / 'backup').exists())
                path.write_text(original)

    def test_foreign_postinstall_edit_is_not_overwritten_by_rollback(self):
        install(self.release, self.target, apply=True)
        (self.target / NAMES[0]).write_text('foreign = 3\n')
        with self.assertRaises(ValueError):
            install(self.release, self.target, apply=True, rollback=True)
        self.assertEqual((self.target / NAMES[1]).read_text(), 'value = 2\n')

    def test_runtime_slices_are_explicit_and_unknown_profiles_are_rejected(self):
        for profile in ('image_worker', 'image_runtime', 'live_contract', 'first_page', 'standard_body',
                        'website_owner', 'proxy_admission', 'web_redirect_parallel',
                        'web_queue_listener', 'web_queue_submit'):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                release, target = root / 'release', root / 'target'
                release.mkdir()
                target.mkdir()
                (release / 'candidate').mkdir()
                entries = []
                for name in SLICES[profile]:
                    (target / name).write_text('value = 1\n')
                    (release / 'candidate' / name).write_text('value = 2\n')
                    entries.append(dict(name=name, before_sha256=file_hash(target / name),
                                        after_sha256=file_hash(release / 'candidate' / name)))
                manifest = dict(release_id='synthetic', slice=profile, files=entries)
                (release / 'manifest.json').write_text(json.dumps(manifest))
                self.assertFalse(install(release, target)['mutated'])
                self.assertEqual(install(release, target, apply=True)['status'], 'installed')
                self.assertEqual(install(release, target, rollback=True, apply=True)['status'], 'rolled_back')
                manifest['slice'] = 'untrusted'
                (release / 'manifest.json').write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, 'release slice differs'):
                    install(release, target, apply=True)

    def public_contract_release(self, content):
        entries = []
        for name in ('api_guide.py', 'api-guide.md'):
            (self.target / name).write_text('value = 1\n' if name.endswith('.py') else '# Old guide\n')
            candidate = 'value = 2\n' if name.endswith('.py') else content
            (self.release / 'candidate' / name).write_bytes(candidate.encode() if isinstance(candidate, str) else candidate)
            entries.append(dict(name=name, before_sha256=file_hash(self.target / name),
                                after_sha256=file_hash(self.release / 'candidate' / name)))
        (self.release / 'manifest.json').write_text(json.dumps(dict(
            release_id='public-contract-test', slice='public_contract', files=entries)))

    def test_public_contract_markdown_install_and_rollback(self):
        self.public_contract_release('# 接入指南\n\n图片新采已退役。\n')
        self.assertFalse(install(self.release, self.target)['mutated'])
        self.assertEqual(install(self.release, self.target, apply=True)['status'], 'installed')
        self.assertIn('图片新采已退役', (self.target / 'api-guide.md').read_text())
        self.assertFalse(install(self.release, self.target, rollback=True)['mutated'])
        self.assertEqual(install(self.release, self.target, rollback=True, apply=True)['status'], 'rolled_back')
        self.assertEqual((self.target / 'api-guide.md').read_text(), '# Old guide\n')

    def test_empty_or_invalid_utf8_markdown_refuses_before_backup(self):
        for content in (b'\xff', b'   \n'):
            with self.subTest(content=content):
                self.public_contract_release(content)
                with self.assertRaises(ValueError):
                    install(self.release, self.target, apply=True)
                self.assertFalse((self.release / 'backup').exists())

    def test_changed_markdown_digest_refuses_before_backup(self):
        self.public_contract_release('# New guide\n')
        (self.target / 'api-guide.md').write_text('# Foreign edit\n')
        with self.assertRaisesRegex(ValueError, 'live digest changed'):
            install(self.release, self.target, apply=True)
        self.assertFalse((self.release / 'backup').exists())

    def test_domain_slice_installs_and_removes_only_the_owned_new_module(self):
        names = ('google_serp_domains.py', 'middle_live_runtime.py', 'middle_direct.py')
        entries = []
        for name in names:
            if name != 'google_serp_domains.py':
                (self.target / name).write_text('value = 1\n')
            (self.release / 'candidate' / name).write_text('value = 2\n')
            entries.append(dict(name=name, before_sha256=None if name == 'google_serp_domains.py'
                                else file_hash(self.target / name),
                                after_sha256=file_hash(self.release / 'candidate' / name)))
        (self.release / 'manifest.json').write_text(json.dumps(dict(
            release_id='domains', slice='domain_labels', files=entries)))
        self.assertFalse(install(self.release, self.target)['mutated'])
        install(self.release, self.target, apply=True)
        self.assertEqual((self.target / names[0]).read_text(), 'value = 2\n')
        (self.target / names[0]).write_text('foreign = 3\n')
        with self.assertRaises(ValueError):
            install(self.release, self.target, rollback=True, apply=True)
        self.assertEqual((self.target / names[0]).read_text(), 'foreign = 3\n')
        (self.target / names[0]).write_text('value = 2\n')
        install(self.release, self.target, rollback=True, apply=True)
        self.assertFalse((self.target / names[0]).exists())
        self.assertEqual((self.target / names[1]).read_text(), 'value = 1\n')

    def test_new_domain_module_never_overwrites_an_existing_or_symlinked_file(self):
        names = ('google_serp_domains.py', 'middle_live_runtime.py', 'middle_direct.py')
        entries = []
        for name in names:
            (self.target / name).write_text('existing = 1\n')
            (self.release / 'candidate' / name).write_text('candidate = 2\n')
            entries.append(dict(name=name, before_sha256=None if name == names[0]
                                else file_hash(self.target / name),
                                after_sha256=file_hash(self.release / 'candidate' / name)))
        (self.release / 'manifest.json').write_text(json.dumps(dict(
            release_id='domains', slice='domain_labels', files=entries)))
        with self.assertRaises(ValueError):
            install(self.release, self.target, apply=True)
        (self.target / names[0]).unlink()
        (self.target / names[0]).symlink_to(self.root / 'missing')
        with self.assertRaises(ValueError):
            install(self.release, self.target, apply=True)
        self.assertFalse((self.release / 'backup').exists())

    def test_failed_domain_install_removes_its_added_module_and_preserves_old_files(self):
        entries = []
        names = SLICES['domain_labels']
        for name in names:
            if name != names[0]:
                (self.target / name).write_text('old = 1\n')
            (self.release / 'candidate' / name).write_text('new = 2\n')
            entries.append(dict(name=name, before_sha256=None if name == names[0]
                                else file_hash(self.target / name),
                                after_sha256=file_hash(self.release / 'candidate' / name)))
        (self.release / 'manifest.json').write_text(json.dumps(dict(
            release_id='domains', slice='domain_labels', files=entries)))

        def fail_second(source, target):
            if target.name == names[1]:
                raise OSError('injected copy failure')
            replace_file(source, target)

        with patch('scripts.install_aiapp124_safety.replace_file', side_effect=fail_second):
            with self.assertRaises(OSError):
                install(self.release, self.target, apply=True)
        self.assertFalse((self.target / names[0]).exists())
        for name in names[1:]:
            self.assertEqual((self.target / name).read_text(), 'old = 1\n')


if __name__ == '__main__':
    unittest.main()
