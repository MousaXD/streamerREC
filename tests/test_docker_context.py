"""The closed Docker build context must include every explicit COPY input."""
import shlex
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DockerContextTests(unittest.TestCase):
    def test_recorder_and_proxy_copy_inputs_are_allowlisted(self):
        rules = [line.strip() for line in (ROOT / '.dockerignore').read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith('#')]
        self.assertEqual(rules[0], '*')
        allowed = {rule[1:] for rule in rules if rule.startswith('!')}
        # Keep this a flat, explicit allowlist: credentials, recordings and
        # deployment snapshots must never enter the build context by glob.
        for name in allowed:
            self.assertEqual(Path(name).name, name)
            self.assertFalse(any(char in name for char in '*?[]/\\'))
            self.assertTrue((ROOT / name).is_file(), name)
        for recipe in ('Dockerfile', 'Dockerfile.ingress', 'Dockerfile.egress'):
            for line in (ROOT / recipe).read_text().splitlines():
                if not line.startswith('COPY '):
                    continue
                inputs = shlex.split(line)[1:-1]
                self.assertTrue(inputs, (recipe,line))
                for name in inputs:
                    self.assertIn(name, allowed, f'{recipe}: missing context input {name}')
                    self.assertTrue((ROOT / name).is_file(), name)
