"""No network, source downloads, native compilation or package installation."""
import hashlib
import unittest
from unittest.mock import patch

from scripts import prepare_curl_zstd_recipe as recipe


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class NativeRecipePreparationTests(unittest.TestCase):
    def test_exact_inputs_and_output_required(self):
        source=b'\n'.join(old for old,_ in recipe.ANCHORS)+b'\n# unrelated source\n'
        expected=b'\n'.join(new for _,new in recipe.ANCHORS)+b'\n# unrelated source\n'
        archive=b'fixture archive only'
        with patch.multiple(recipe,SOURCE_SHA256=sha(source),ARCHIVE_SHA256=sha(archive),
                            ARCHIVE_SIZE=len(archive),RECIPE_SHA256=sha(expected)):
            self.assertEqual(recipe.prepare(source,archive),expected)
            for bad_source,bad_archive in ((source+b' ',archive),(source,archive+b' '),
                                           (source,archive[:-1]+b'!')):
                with self.assertRaises(ValueError):
                    recipe.prepare(bad_source,bad_archive)
            with patch.object(recipe,'RECIPE_SHA256','0'*64),self.assertRaises(ValueError):
                recipe.prepare(source,archive)

    def test_even_reviewed_input_must_have_unique_anchors(self):
        source=b'\n'.join(old for old,_ in recipe.ANCHORS)
        archive=b'fixture archive only'
        for raw in (source+recipe.ANCHORS[0][0],b'absent anchors'):
            with patch.multiple(recipe,SOURCE_SHA256=sha(raw),ARCHIVE_SHA256=sha(archive),
                                ARCHIVE_SIZE=len(archive)),self.assertRaisesRegex(ValueError,'anchor'):
                recipe.prepare(raw,archive)


    def test_native_probe_refuses_unreviewed_archive_before_compiler(self):
        from scripts import probe_zstd_source
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            archive=Path(directory)/'zstd.tar.gz'
            archive.write_bytes(b'unreviewed archive')
            with patch.object(probe_zstd_source.subprocess,'run') as run:
                with self.assertRaises(ValueError):
                    probe_zstd_source.probe(archive)
                run.assert_not_called()
