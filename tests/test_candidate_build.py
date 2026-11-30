import unittest
from unittest.mock import patch

from scripts import build_candidate as candidate


class CandidateBuildTests(unittest.TestCase):
    def test_manifest_allows_only_flat_explicit_runtime_files(self):
        dockerfile = b'FROM fixture\nCOPY main.py index.html media_metadata.py ./\nUSER fixture\n'
        files, recipe = candidate.manifest(dockerfile)
        self.assertEqual(files,['main.py','index.html','media_metadata.py'])
        self.assertEqual(recipe,'FROM fixture\nCOPY <runtime-files> ./\nUSER fixture\n')
        for invalid in (b'COPY main.py ../private index.html ./\n',b'COPY main.py *.py index.html ./\n',
                        b'COPY main.py index.html /other\n',b'COPY main.py main.py index.html ./\n',
                        b'COPY main.py helper.py ./\n',b'COPY main.py index.html ./\nCOPY main.py index.html ./\n'):
            with self.subTest(value=invalid),self.assertRaises(ValueError):
                candidate.manifest(invalid)

    def test_source_layer_rejects_dependency_changes_and_removed_runtime_files(self):
        base = {'Dockerfile':b'FROM fixture\nCOPY main.py index.html helper.py ./\n',
                'requirements.lock':b'pin','requirements.txt':b'pin'}
        for changed in ({'requirements.lock':b'new pin'},
                        {'Dockerfile':b'FROM other\nCOPY main.py index.html helper.py ./\n'},
                        {'Dockerfile':b'FROM fixture\nCOPY main.py index.html ./\n'}):
            with patch.object(candidate,'source',side_effect=lambda rev,name: (base if rev=='old' else {**base,**changed})[name]):
                with self.assertRaises(ValueError):
                    candidate.check_build_contract('old','new')
        with patch.object(candidate,'source',side_effect=lambda rev,name: base[name] if rev=='old' or name!='Dockerfile' else b'FROM fixture\nCOPY main.py index.html helper.py added.py ./\n'):
            self.assertEqual(candidate.check_build_contract('old','new')[1][-1],'added.py')

    def test_refuse_latest_and_dirty_tree_before_docker(self):
        with patch.object(candidate,'run') as run:
            with self.assertRaises(ValueError):
                candidate.build('streamerrec-streamrec:latest','1234567','abcdef0')
            run.assert_not_called()
        with patch.object(candidate,'git',return_value=b' M main.py\n'),patch.object(candidate,'inspect') as inspect:
            with self.assertRaises(ValueError):
                candidate.build('streamerrec-streamrec:rollback-fixture','1234567','abcdef0')
            inspect.assert_not_called()

    def test_candidate_must_preserve_config_and_exact_layer_prefix(self):
        base={'RootFS':{'Layers':['fixture1','fixture2']},'Config':{'User':'fixture','Labels':{'title':'fixture'},'Cmd':['server']}}
        good={'RootFS':{'Layers':['fixture1','fixture2','source']},'Config':{'User':'fixture','Labels':{'title':'fixture','org.opencontainers.image.revision':'rev'},'Cmd':['server']}}
        candidate.verify_image_contract(base,good,'rev')
        for bad in ({**good,'RootFS':{'Layers':['fixture1','fixture2','source','extra']}},
                    {**good,'Config':{**good['Config'],'User':'root'}},
                    {**good,'Config':{**good['Config'],'Cmd':['other']}}):
            with self.assertRaises(ValueError):candidate.verify_image_contract(base,bad,'rev')
