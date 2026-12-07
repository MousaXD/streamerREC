import unittest
from pathlib import Path

from scripts.deployment_preflight import blockers, recorder_isolation, assess_worker, expected_worker_fingerprint, WORKER_SOURCES, probe_worker
from scripts.build_candidate import MIN_FREE_BYTES


class DeploymentPreflightTests(unittest.TestCase):
    def test_legacy_worker_only_receives_safe_ping(self):
        from unittest.mock import patch
        for capability in ({},{'worker_status_protocol':True},{'worker_status_protocol':'1'},{'worker_status_protocol':2}):
            with self.subTest(capability=capability),patch('scripts.deployment_preflight.worker_response',return_value={'ok':True,'busy':False,**capability}) as call:
                self.assertEqual(probe_worker('fixture'),(True,None,'unavailable',None))
                call.assert_called_once_with('ping')

    def test_capable_worker_status_includes_playback_and_transcription(self):
        from unittest.mock import patch,call
        digest='a'*64
        status={'protocol_version':1,'source_fingerprint':digest,'busy':{'transfer':False,'transcription':True,'playback':False}}
        with patch('scripts.deployment_preflight.worker_response',side_effect=[{'ok':True,'busy':False,'worker_status_protocol':1},status]) as probe,patch('scripts.deployment_preflight.expected_worker_fingerprint',return_value=digest):
            self.assertEqual(probe_worker('fixture'),(True,False,'matches_candidate',False))
            self.assertEqual(probe.call_args_list,[call('ping'),call('worker_status')])

    def test_worker_identity_and_all_activity_fail_closed(self):
        digest='a'*64
        status={'protocol_version':1,'source_fingerprint':digest,'busy':{'transfer':False,'transcription':False,'playback':False},'active_work_requests':0}
        self.assertEqual(assess_worker(status,digest),('matches_candidate',True))
        self.assertEqual(assess_worker(status,'b'*64),('different_source',True))
        self.assertEqual(assess_worker({**status,'busy':{**status['busy'],'playback':True}},digest),('matches_candidate',False))
        self.assertEqual(assess_worker({**status,'active_work_requests':1},digest),('matches_candidate',False))
        for active in (None,True,-1,6,'0'):
            self.assertEqual(assess_worker({**status,'active_work_requests':active},digest),('matches_candidate',None))
        for value in ({},{**status,'protocol_version':True},{**status,'source_fingerprint':None},{**status,'busy':{'transfer':False,'transcription':False}}):
            self.assertEqual(assess_worker(value,digest),('unavailable',None))

    def test_worker_fingerprint_matches_fixed_source_contract(self):
        import hashlib
        from unittest.mock import patch
        payloads={name:name.encode()*2 for name in WORKER_SOURCES}
        expected=hashlib.sha256(b''.join(n.encode()+b'\0'+len(payloads[n]).to_bytes(8,'big')+payloads[n] for n in WORKER_SOURCES)).hexdigest()
        with patch('scripts.deployment_preflight.images.source',side_effect=lambda rev,name:payloads[name]):
            self.assertEqual(expected_worker_fingerprint('fixture'),expected)
    def test_missing_and_active_state_fail_closed(self):
        kwargs=dict(isolated=True,rollback_matches=True,candidate_verified=True,disk_free=MIN_FREE_BYTES,
                    backup_idle=True,transcription_idle=True)
        healthy=dict(integrity=True,runtime_healthy=True,runtime_active=0,db_active=0,pending_jobs=0,durable_drain=True)
        self.assertEqual(blockers(healthy,**kwargs),[])
        for update in ({'runtime_active':1},{'db_active':1},{'runtime_active':False},{'pending_jobs':1},{'durable_drain':False}):
            self.assertTrue(blockers({**healthy,**update},**kwargs))
        self.assertTrue(blockers({},**kwargs))

    def test_worker_and_storage_blockers(self):
        state=dict(integrity=True,runtime_healthy=True,runtime_active=0,db_active=0,pending_jobs=0,durable_drain=True)
        result=blockers(state,isolated=False,rollback_matches=False,candidate_verified=False,disk_free=0,backup_idle=False,transcription_idle=False)
        self.assertEqual(len(result),6)

    def test_isolation_checks_mounts_privileges_and_network(self):
        root=Path('/fixture')
        host={'ReadonlyRootfs':True,'CapDrop':['ALL'],'SecurityOpt':['no-new-privileges:true'],'PortBindings':{}}
        mounts=[{'Destination':'/recordings','Source':'/fixture/recordings','RW':True,'Type':'bind'},
                {'Destination':'/backup-control','Source':'/fixture/backup-control','RW':False,'Type':'bind'}]
        container={'HostConfig':host,'Mounts':mounts}
        network={'Internal':True,'Driver':'bridge'}
        self.assertTrue(recorder_isolation(container,[network],root))
        self.assertFalse(recorder_isolation(container,[network,network],root))
        self.assertFalse(recorder_isolation(container,[{'Internal':False,'Driver':'bridge'}],root))
        self.assertFalse(recorder_isolation({**container,'HostConfig':{**host,'Privileged':True}},[network],root))
        self.assertFalse(recorder_isolation({**container,'Mounts':[mounts[0],{**mounts[1],'RW':True}]},[network],root))
