import unittest

from evolis.core.secrets.redaction import erase_exact


class ExactErasureTest(unittest.TestCase):
    def test_nested_keys_and_values_and_literal_metacharacters(self):
        secret = 'fixture.*[value]\n新'
        original = {'a' + secret: [secret + 'x' + secret, {'b': 7, 'c': False}], 'unrelated': 'fixture'}
        self.assertEqual(erase_exact(original, [secret, '']), {'a': ['x', {'b': 7, 'c': False}],
                                                               'unrelated': 'fixture'})
        self.assertIn('a' + secret, original)

    def test_overlapping_literals_and_recreated_value(self):
        self.assertEqual(erase_exact('x abcdef x abc y', ['abc', 'abcdef']), 'x  x  y')
        self.assertEqual(erase_exact('aabcbc', ['abc']), '')

    def test_colliding_keys_fail_closed_without_values(self):
        with self.assertRaisesRegex(ValueError, '^Result keys collide after credential erasure\\.$'):
            erase_exact({'prefix': 'one', 'prefixsecret': 'two'}, ['secret'])
