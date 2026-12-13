import copy
import unittest
from .test_m2 import BASE_CONFIG
from .monitor import SystemMonitor

class RemoteTest(unittest.TestCase):
    def test_remote(self):
        cfg=copy.deepcopy(BASE_CONFIG)
        cfg['cloud']['remote_telemetry']=True
        m=SystemMonitor(cfg)
        self.assertFalse(m.route_status()['cloud_available'])
        t=dict(q_c=2,busy_workers=1,completed=10,u_c=37,sequence=2,epoch='a')
        self.assertTrue(m.update_cloud_telemetry(t))
        self.assertFalse(m.update_cloud_telemetry(dict(t,sequence=1,q_c=0)))
        self.assertEqual(m.get_state()['q_c'],2)
        self.assertEqual(m.get_state()['u_c'],37)
        m.on_network_transfer(64,64,edge_round_trip_ms=45,cloud_residence_ms=5,source='active',update_goodput=False)
        self.assertEqual(m.get_state()['rtt_ms'],40)
        self.assertEqual(m.get_state()['tau_hat_bps'],0)
        self.assertEqual(m.probe_bytes,128)
        m.stop()
