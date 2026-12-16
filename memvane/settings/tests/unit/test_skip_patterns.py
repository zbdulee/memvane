"""Git is the test oracle; the runtime matcher does not invoke check-ignore."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from memvane.settings.skip_patterns import matches, pattern_list, policy


PATTERN_CASES = (
    ('', '/'), ('# comment', r'\#note', r'\!note'), ('  leading', 'trail ', r'trail\ '),
    ('/build',), ('docs/build',), ('build/',), ('build',), ('node_modules/',),
    ('/docs/draft.md',), ('/A.TXT',), ('?.md',), ('[!a-c].txt',), ('[^a-c].txt',),
    ('[a-c].txt',), ('[]a].txt',), ('[broken',), ('foo\\',), ('**',), ('/**',), ('/**/',),
    ('**/keep.md',), ('docs/**/keep.md',), ('docs/**',), ('docs/**/**/keep.md',),
    ('docs/**', '!docs/one/', '!docs/one/keep.md'),
    ('docs/', '!docs/keep.md'), ('docs/*', '!docs/keep.md'),
    ('*.md', '!keep.md', '/docs/keep.md'), ('!*.md', '*.md'),
    ('**/docs/**/',), ('a//b',), ('\ufeffbuild',), ('x\\\\',),
)
FILES = (
    'A.txt', 'a.txt', 'b.txt', 'd.txt', '].txt', '#note', '!note', '  leading',
    'trail', 'trail ', '[broken', 'foo', 'é.md', 'e\u0301.md', 'x.md', 'keep.md',
    'Docs/keep.md', 'docs/draft.md', 'docs/keep.md', 'docs/build',
    'docs/one/keep.md', 'docs/one/two/keep.md', 'x/build/leaf.md',
    'build/leaf.md', 'rebuild/leaf.md', 'x/node_modules/leaf.md', 'a/b', 'x\\',
)
DIRECTORIES = ('Docs', 'docs', 'docs/one', 'build', 'rebuild', 'x/node_modules')


class SkipPatternTests(unittest.TestCase):
    def test_git_check_ignore(self):
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}
            root = Path(scratch)

            def git(*arguments, input=None):
                return subprocess.run(['git', '-C', scratch, *arguments], input=input,
                                      env=env, capture_output=True, check=False)

            result = git('init', '-q')
            self.assertEqual(result.returncode, 0, result.stderr)
            for path in DIRECTORIES:
                root.joinpath(path).mkdir(parents=True, exist_ok=True)
            root.joinpath('docs/build').touch()
            paths = (*FILES, *DIRECTORIES)
            query = b'\0'.join(os.fsencode(path) for path in paths) + b'\0'
            for ignore_case in (False, True):
                for lines in PATTERN_CASES:
                    with self.subTest(ignorecase=ignore_case, lines=lines):
                        root.joinpath('.gitignore').write_bytes(('\n'.join(lines) + '\n').encode('utf-8'))
                        result = git('-c', f'core.ignorecase={str(ignore_case).lower()}',
                                     'check-ignore', '--no-index', '--stdin', '-z', input=query)
                        self.assertIn(result.returncode, (0, 1), result.stderr)
                        expected = {os.fsdecode(path) for path in result.stdout.split(b'\0') if path}
                        actual = {path for path in paths if matches(path, lines,
                                  directory=path in DIRECTORIES, ignore_case=ignore_case)}
                        self.assertEqual(actual, expected)

    def test_s09_canonical_or_distinct_file_spelling_and_symlink_rejection(self):
        from memvane.settings.api import SkipPaths, excluded_source

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            physical = 'Résumé.md'
            (root / physical).write_text('fixture')
            (root / 'link.md').symlink_to(root / physical)
            policy = SkipPaths.policy(root, [physical], physical=True)
            self.assertTrue(excluded_source(physical, policy))
            self.assertTrue(excluded_source('link.md', policy))
            for alias in ('RÉSUMÉ.md', 'Re\u0301sume\u0301.md'):
                requested = root / alias
                if requested.exists():
                    self.assertTrue(requested.samefile(root / physical))
                    self.assertTrue(excluded_source(alias, policy))
                else:
                    requested.write_text('distinct inode')
                    self.assertFalse(requested.samefile(root / physical))
                    self.assertFalse(excluded_source(alias, policy))

    def test_unsupported_syntax_is_rejected_by_the_writer_and_scoped_on_read(self):
        lines = ['/docs/ab**c', 'assets/[[:alnum:]]', '/extra/[z-a]', r'/build/out\/release']
        self.assertIsNone(pattern_list(lines, strict=True))
        self.assertEqual(pattern_list(lines), lines)
        self.assertEqual(policy(tuple(lines)).issues, (
            (1, 'embedded_double_star', 'docs'), (2, 'posix_character_class', 'assets'),
            (3, 'descending_range', 'extra'), (4, 'escaped_separator', 'build'),
        ))
        self.assertTrue(matches('docs/unrelated.md', lines))
        self.assertFalse(matches('docs-other/unrelated.md', lines))
        self.assertFalse(matches('src/unrelated.md', lines))
        self.assertTrue(matches('src/unrelated.md', ['zz**xx']))

    def test_order_and_literal_spaces_survive_settings_validation(self):
        lines = ['a', '!a', 'a', '', r'draft\ ']
        self.assertEqual(pattern_list(lines, strict=True), lines)
        self.assertTrue(matches('a', lines))
        self.assertFalse(matches('a', ['a', '!a']))
        self.assertTrue(matches('draft ', lines))
        self.assertFalse(matches('draft', lines))
