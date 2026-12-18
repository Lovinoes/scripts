"""Offline multiprocessing tests, including actual spawn and 256 sender threads."""
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import pixelpings as sender
import pixelpings_multi as multi


def offline_child(index,config,retry_delay,stop,messages):
    import pixelpings_monitor as monitor_module
    class FakeSocket:
        def __init__(self,*args):pass
        def setsockopt(self,*args):pass
        def settimeout(self,*args):pass
        def recvmsg(self,*args):
            time.sleep(.02)
            raise socket.timeout()
        def sendto(self,*args):raise AssertionError('A matching pixel must not be sent')
        def close(self):pass
    def ready(m):
        m.matches=set(m.targets)
        m.last_event=time.monotonic()
    timer=threading.Timer(3,stop.set)
    timer.start()
    try:
        with patch.object(socket,'socket',FakeSocket),patch.object(monitor_module.CanvasMonitor,'start',ready):
            multi.run_partition(index,config,retry_delay,stop,messages)
    finally:timer.cancel();timer.join()


class MultiTests(unittest.TestCase):
    def targets(self,n=200):
        return sender.load_solid_targets(10,20,n,1,'2001:678:ed0:1225::/64','ffffff')[0]

    def test_partition_rate_sources_pixels_workers(self):
        targets=self.targets()
        pool=sender.SourcePool(16000,'2001:db8:1::/48,2001:db8:2::/48,2001:db8:3::/48,2001:db8:4::/48')
        parts=multi.plan_partitions(targets,pool,256,4)
        self.assertEqual([p['rate'] for p in parts],[4000]*4)
        self.assertEqual([p['workers'] for p in parts],[64]*4)
        self.assertEqual(sum(len(p['targets']) for p in parts),len(targets))
        self.assertEqual(len({t for p in parts for t in p['targets']}),len(targets))
        self.assertEqual(len({a[:8] for p in parts for a in p['addresses']}),160)
        for p in parts:
            child=sender.SourcePool.from_partition(p['rate'],p['networks'],p['addresses'])
            self.assertEqual(child.addresses,p['addresses'])
            self.assertEqual(child.count,40)
            self.assertEqual(child.per_source_rate,100)
        odd=multi.plan_partitions(targets,sender.SourcePool(901,'2001:db8:1::/48'),9,4)
        self.assertEqual(sum(p['rate'] for p in odd),901)
        self.assertEqual(sum(p['workers'] for p in odd),9)
        self.assertTrue(all(p['rate']<=len(p['addresses'])*100 for p in odd))
        with self.assertRaises(ValueError):multi.plan_partitions(targets,pool,2,4)

    def test_spawn_256_threads_reports_and_shutdown(self):
        pool=sender.SourcePool(16000,'2001:db8:1::/48,2001:db8:2::/48')
        parts=multi.plan_partitions(self.targets(),pool,256,2)
        with tempfile.TemporaryDirectory() as d:
            report=Path(d)/'multi.json'
            self.assertEqual(multi.run_multi(parts,2,report,{'requested_pps':16000,'workers':256,'processes':2},offline_child),0)
            result=json.loads(report.read_text())
        self.assertEqual(result['ready_processes'],2)
        self.assertEqual(result['sent'],0)
        self.assertEqual(result['canvas']['visible_pixels'],200)
        pids={s['pid'] for s in result['process_status'].values()}
        self.assertEqual(len(pids),2)
        self.assertNotIn(os.getpid(),pids)
        self.assertEqual(sum(s['workers'] for s in result['process_status'].values()),256)
        self.assertTrue(result['stopped'])


if __name__=='__main__':unittest.main(verbosity=2)
