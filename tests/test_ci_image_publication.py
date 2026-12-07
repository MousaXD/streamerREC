"""Exercise release publication guards with a stub; no Docker or registry access."""
import os
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/publish_ci_images.sh'
SHA = 'a' * 40
DIGEST = 'sha256:' + 'b' * 64


@unittest.skipUnless(shutil.which('bash') and os.name == 'posix', 'Requires Bash')
class ImagePublicationTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        self.log = root / 'calls'
        self.summary = root / 'summary'
        self.evidence = root / 'evidence.json'
        self.evidence.write_text(json.dumps({'schema': 1, 'revision': SHA,
            'reviewed_inventory_sha256': 'd' * 64, 'publication_inventory_sha256': 'e' * 64,
            'image_ids': {kind: 'sha256:' + 'c' * 64 for kind in ('recorder', 'egress', 'ingress', 'signer')}}))
        docker = root / 'docker'
        docker.write_text('''#!/bin/sh
printf '%s\\n' "$*" >> "$FIXTURE_LOG"
case "$1 $2" in
  'manifest inspect')
    case "$FIXTURE_MODE" in
      existing) [ "$3" != "ghcr.io/example/streamerrec-signer:v1.2.3" ] || exit 0 ;;
      denied) printf 'denied: access denied\\n' >&2; exit 1 ;;
    esac
    printf 'no such manifest: %s\\n' "$3" >&2; exit 1 ;;
  'image inspect')
    revision=$GITHUB_SHA
    case "$FIXTURE_MODE:$5" in
      wrong-revision:*) revision=0000000000000000000000000000000000000000 ;;
    esac
    printf '%s|%s|%s|https://github.com/%s\\n' "$FIXTURE_IMAGE_ID" "$revision" "$RELEASE_VERSION" "$GITHUB_REPOSITORY" ;;

esac
case "$1" in
  tag) exit 0 ;;
  push)
    case "$2:$FIXTURE_MODE" in
      *:sha-*:mismatch) printf 'digest: sha256:%064d size: 123\\n' 0 ;;
      *) printf 'digest: %s size: 123\\n' "$FIXTURE_DIGEST" ;;
    esac ;;
  *) exit 99 ;;
esac
''')
        docker.chmod(0o700)
        # The restricted fixture PATH must include the running interpreter;
        # in the canonical Python image it lives outside os.defpath.
        (root / 'python3').symlink_to(Path(sys.executable).resolve())
        self.env = {
            'PATH': str(root) + os.pathsep + os.defpath,
            'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
            'GITHUB_REF': 'refs/heads/main', 'GITHUB_REPOSITORY': 'Example/StreamerREC',
            'GITHUB_SHA': SHA, 'GITHUB_STEP_SUMMARY': str(self.summary),
            'RELEASE_VERSION': 'v1.2.3', 'FIXTURE_LOG': str(self.log),
            'FIXTURE_DIGEST': DIGEST, 'FIXTURE_IMAGE_ID': 'sha256:' + 'c' * 64, 'FIXTURE_MODE': '',
            'RELEASE_EVIDENCE_FILE': str(self.evidence), 'REVIEWED_INVENTORY_SHA256': 'd' * 64,
        }

    def invoke(self, **overrides):
        return subprocess.run(['bash', str(SCRIPT)], env={**self.env, **overrides},
                              capture_output=True, text=True, timeout=10)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_invalid_dispatch_rejected_before_registry_access(self):
        for invalid in ({'GITHUB_EVENT_NAME': 'push'}, {'GITHUB_REF': 'refs/heads/other'},
                        {'RELEASE_VERSION': 'latest'}, {'GITHUB_SHA': 'main'}):
            with self.subTest(invalid=invalid):
                self.assertNotEqual(self.invoke(**invalid).returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_existing_tag_refuses_all_publication(self):
        result = self.invoke(FIXTURE_MODE='existing')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Refusing to replace existing image tag', result.stderr)
        self.assertFalse(any(call.startswith('push ') for call in self.calls()))

    def test_unknown_registry_error_fails_closed(self):
        result = self.invoke(FIXTURE_MODE='denied')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Cannot establish that image tag is absent', result.stderr)
        self.assertFalse(any(call.startswith('push ') for call in self.calls()))

    def test_all_four_image_digests_are_recorded(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        pushes = [call for call in self.calls() if call.startswith('push ')]
        for suffix in ('', '-egress', '-ingress', '-signer'):
            name = 'ghcr.io/example/streamerrec' + suffix
            self.assertIn(f'push {name}:v1.2.3', pushes)
            self.assertIn(f'push {name}:sha-{SHA}', pushes)
            self.assertIn(f'{name}@{DIGEST}', self.summary.read_text())
        self.assertEqual(len(pushes), 8)
        manifest = json.loads(self.summary.read_text().split('```json\n')[1].split('\n```')[0])
        self.assertEqual(manifest['revision'], SHA)
        self.assertEqual(manifest['reviewed_inventory_sha256'], 'd' * 64)
        self.assertEqual(len(manifest['images']), 4)
        self.assertTrue(all(i['digest'] == DIGEST for i in manifest['images']))

    def test_mismatched_sha_tag_digest_is_failure(self):
        result = self.invoke(FIXTURE_MODE='mismatch')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(DIGEST, self.summary.read_text())
        self.assertEqual(sum(call.startswith('push ') for call in self.calls()), 2)
        self.assertNotIn('Complete release manifest', self.summary.read_text())

    def test_wrong_local_revision_rejected_before_registry_access(self):
        result = self.invoke(FIXTURE_MODE='wrong-revision')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unverified local candidate', result.stderr)
        self.assertFalse(any(call.startswith(('manifest ', 'push ')) for call in self.calls()))

    def test_changed_image_after_inventory_rejected_before_registry_access(self):
        result = self.invoke(FIXTURE_IMAGE_ID='sha256:' + 'f' * 64)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('differs from verified publication evidence', result.stderr)
        self.assertFalse(any(call.startswith(('manifest ', 'push ')) for call in self.calls()))

    def test_wrong_review_digest_or_missing_evidence_refused(self):
        self.assertNotEqual(self.invoke(REVIEWED_INVENTORY_SHA256='f' * 64).returncode, 0)
        self.assertEqual(self.calls(), [])
        self.evidence.unlink()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.calls(), [])
