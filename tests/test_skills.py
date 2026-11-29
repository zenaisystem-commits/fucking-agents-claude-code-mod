import tempfile
import unittest
from pathlib import Path
from claude_free.agent import pack, skills


class SkillFoundationTests(unittest.TestCase):
    def test_native_format_and_install(self):
        with tempfile.TemporaryDirectory() as d:
            result = pack.install_pack(d)
            self.assertEqual(len(result['skills_installed']), 7)
            for name, content in skills.SKILLS.items():
                self.assertEqual((Path(d) / 'skills' / name / 'SKILL.md').read_text(), content)
                self.assertTrue(content.startswith('---\nname: ' + name + '\ndescription: >-\n'))
                self.assertNotIn('\nallowed-tools:', content)
                self.assertNotIn('\nhooks:', content)
                self.assertLess(len(content.splitlines()), 500)
            self.assertEqual(len(pack.install_pack(d)['skills_skipped']), 7)

    def test_preserve_and_explicit_force(self):
        with tempfile.TemporaryDirectory() as d:
            skills.install_skills(d)
            file = Path(d) / 'skills' / 'autonomous-skill-evolution' / 'SKILL.md'
            file.write_text('custom')
            skills.install_skills(d)
            self.assertEqual(file.read_text(), 'custom')
            skills.install_skills(d, force=True)
            self.assertEqual(file.read_text(), skills.SKILLS['autonomous-skill-evolution'])

    def test_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / 'profile'; root.mkdir()
            outside = Path(d) / 'outside'; outside.mkdir()
            (root / 'skills').symlink_to(outside, target_is_directory=True)
            with self.assertRaises(RuntimeError):
                skills.install_skills(root)
            self.assertFalse(list(outside.iterdir()))

    def test_skill_file_symlink_rejected_even_force(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / 'profile'; target = root / 'skills' / 'autonomous-skill-evolution'
            target.mkdir(parents=True)
            outside = Path(d) / 'outside'; outside.write_text('untouched')
            (target / 'SKILL.md').symlink_to(outside)
            with self.assertRaises(RuntimeError):
                skills.install_skills(root, force=True)
            self.assertEqual(outside.read_text(), 'untouched')

    def test_project_source_policy_preserved(self):
        from claude_free.cli.launcher import command
        args = command('/fake/claude', [])
        self.assertEqual(args[args.index('--setting-sources') + 1], 'user')
