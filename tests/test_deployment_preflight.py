import unittest
from pathlib import Path

from scripts.deployment_preflight import blockers, recorder_isolation
from scripts.build_candidate import MIN_FREE_BYTES


class DeploymentPreflightTests(unittest.TestCase):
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
