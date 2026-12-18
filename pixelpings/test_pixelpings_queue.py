"""Offline queue/transport regression tests. No real sockets or canvas writes."""
import io
import ipaddress
import queue
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
import pixelpings as sender
import pixelpings_monitor as monitor_module
import pixelpings_queue as transport

ADDRESSES = ['2001:678:ed0:1225:10:724:1234:5600',
             '2001:678:ed0:1225:11:724:0:0',
             '2001:678:ed0:1225:12:724:0:ff00']


def monitor():
    m = monitor_module.CanvasMonitor(ADDRESSES)
    m.last_event = time.monotonic()
    return m


def event(m, address, correct):
    idx = m.address_indices[address]
    rgb = m.targets[idx] if correct else b'\xff\xff\xff'
    m.apply_pixels(idx.to_bytes(3, 'big')+rgb)


class QueueTests(unittest.TestCase):
    def test_solid_rectangle(self):
        targets,size=sender.load_solid_targets(10,20,4,3,'2001:678:ed0:1225::/64','00ff00')
        self.assertEqual(size,(4,3))
        actual={}
        for a in targets:
            v=ipaddress.IPv6Address(a)
            p=v.exploded.split(':')
            actual[(int(p[4]),int(p[5]))]=(int(v)>>8)&0xffffff
        self.assertEqual(actual,{(x,y):0x00ff00 for x in range(10,14) for y in range(20,23)})
        self.assertEqual(len(targets),12)
        edge,_=sender.load_solid_targets(1919,1079,1,1,'2001:678:ed0:1225::/64','000000')
        self.assertEqual(len(edge),1)
        for x,y,w,h in [(0,0,None,1),(0,0,1,0),(0,0,-1,1),(-1,0,1,1),(1919,1079,2,1)]:
            with self.assertRaises(ValueError):sender.load_solid_targets(x,y,w,h,'2001:678:ed0:1225::/64','000000')

    def test_multiple_source_prefixes(self):
        pool=sender.SourcePool(4000,'2001:db8:1::/48, 2001:db8:2::/48')
        self.assertEqual(list(pool.source_counts.values()),[20,20])
        self.assertEqual(pool.rate,4000)
        self.assertEqual(len({s[:8] for s in pool.addresses}),40)
        sources=list(pool.addresses)
        for i,src in enumerate(sources):
            self.assertIn(ipaddress.IPv6Address(src),pool.source_nets[i%2])
        self.assertEqual(pool.assign(80),list(range(40))*2)
        self.assertEqual(pool.addresses,sources)
        low=sender.SourcePool(90,'2001:db8:1::/48,2001:db8:2::/48')
        self.assertEqual(low.count,2)
        self.assertEqual(low.rate,90)
        odd=sender.SourcePool(900,'2001:db8:1::/48,2001:db8:2::/48')
        self.assertEqual(list(odd.source_counts.values()),[5,4])
        small=sender.SourcePool(500,'2001:db8:1::/64,2001:db8:2::/48')
        self.assertEqual(list(small.source_counts.values()),[1,4])
        duplicate=sender.SourcePool(500,'2001:db8:1::/48,2001:db8:1::/48')
        self.assertEqual(len(duplicate.source_nets),1)
        for prefixes in ('2001:db8::/32,2001:db8:1::/48',
                         '2001:db8:1::/48,',',2001:db8:1::/48',
                         '2001:db8:1::/48,invalid','2001:db8:1::/48,192.0.2.0/24',
                         '2001:db8:1::/64,2001:db8:2::/64'):
            with self.assertRaises(ValueError):sender.SourcePool(500,prefixes)

    def test_dedup_retry_and_changed_pixel(self):
        m = monitor()
        m.matches = set(m.targets)
        m.enable_queue()
        for _ in range(100):event(m, ADDRESSES[0], False)
        self.assertEqual(m.queue_status()['queued'], 1)
        cancel = threading.Event()
        a = m.take_pixel(cancel)
        for _ in range(100):event(m, a, False)
        self.assertEqual(m.queue_status()['queued'], 0)
        with patch.object(monitor_module.time, 'monotonic', return_value=100):
            m.last_event = 100
            m.finish_pixel(a, 2)
            self.assertEqual(m.retries, [(102, m.address_indices[a])])
        with patch.object(monitor_module.time, 'monotonic', return_value=102):
            self.assertEqual(m.take_pixel(cancel), a)
            event(m, a, True)
            m.finish_pixel(a, 2)
        self.assertEqual(m.queue_status(), {'queued':0, 'inflight':0, 'retry_wait':0})
        event(m, a, False)
        self.assertEqual(m.queue_status()['queued'], 1)

    def test_stale_monitor_stops(self):
        m = monitor()
        m.enable_queue()
        m.last_event -= 20
        with self.assertRaises(RuntimeError):m.take_pixel(threading.Event())

    def test_snapshot_matches(self):
        m = monitor()
        image = Image.new('RGB', (1920,1080))
        for idx,rgb in m.targets.items():image.putpixel((idx%1920,idx//1920),tuple(rgb))
        data = io.BytesIO();image.save(data,format='PNG')
        self.assertEqual(monitor_module.png_matches(data.getvalue(),m.targets),set(m.targets))

    def test_packet_checksum_and_echo_identity(self):
        src=ipaddress.IPv6Address('2a09:3f06:6767::1').packed
        dst=ipaddress.IPv6Address(ADDRESSES[0]).packed
        t=transport.EchoTracker(b'n'*16,42)
        raw=transport.packet(src,dst,t.nonce,t.identifier,70000,sender.checksum)
        self.assertEqual(sender.checksum(src+dst+struct.pack('!I3xB',64,58)+raw[40:]),0)
        t.pending[70000]=(time.monotonic(),src,dst)
        reply=b'\x81'+raw[41:]
        ancillary=[(socket.IPPROTO_IPV6,socket.IPV6_PKTINFO,src+bytes(4))]
        t.receive(reply,ancillary,('::1',0))
        self.assertEqual(t.replies,0)
        t.receive(reply,ancillary,(ADDRESSES[0],0))
        t.receive(reply,ancillary,(ADDRESSES[0],0))
        self.assertEqual(t.replies,1)
        self.assertFalse(t.pending)
        t.pending[70001]=(time.monotonic()-6,src,dst)
        self.assertEqual(t.measure()['echo_expired'],1)

    def test_continuous_sockets_repair_and_limits(self):
        m=monitor()
        event(m,ADDRESSES[2],True)
        replies=queue.Queue()
        transmissions=[]
        created=[]
        counts={}
        stop=threading.Event()
        pool=sender.SourcePool(500,'2a09:3f06:6767::/48')
        self.assertEqual(len({s[:8] for s in pool.addresses}),5)
        self.assertTrue(all(ipaddress.IPv6Address(s) in pool.source_nets[0] for s in pool.addresses))
        class FakeSocket:
            def __init__(self,*args):created.append(self);self.closed=False
            def setsockopt(self,*args):pass
            def settimeout(self,*args):pass
            def recvmsg(self,*args):
                try:return replies.get(timeout=.01)
                except queue.Empty:raise socket.timeout()
            def sendto(self,raw,destination):
                address=destination[0]
                transmissions.append((time.monotonic(),raw[8:24],address))
                counts[address]=counts.get(address,0)+1
                # First write to the first pixel is ignored by the canvas,
                # despite a successful Echo Reply. It must be retried.
                if address!=ADDRESSES[0] or counts[address]>1:event(m,address,True)
                replies.put((b'\x81'+raw[41:],[(socket.IPPROTO_IPV6,socket.IPV6_PKTINFO,raw[8:24]+bytes(4))],0,destination))
                return len(raw)
            def close(self):self.closed=True
        def overwrite():event(m,ADDRESSES[1],False)
        timers=[threading.Timer(.5,overwrite),threading.Timer(1.15,stop.set)]
        with tempfile.TemporaryDirectory() as d:
            report=Path(d)/'report.json'
            with patch.object(transport.socket,'socket',FakeSocket):
                for timer in timers:timer.start()
                try:r=transport.run_queue(pool,m,5,.1,report,{},sender.checksum,stop)
                finally:
                    for timer in timers:timer.cancel();timer.join()
            self.assertTrue(report.exists())
        self.assertEqual(len(created),6)  # 5 TX + 1 RX, never recreated.
        self.assertTrue(all(s.closed for s in created))
        self.assertEqual(counts,{ADDRESSES[0]:2,ADDRESSES[1]:2})
        self.assertEqual(r['sent'],4)
        self.assertEqual(r['echo_replies'],4)
        self.assertEqual(m.matches,set(m.targets))
        times=[t for t,src,a in transmissions if a==ADDRESSES[0]]
        self.assertGreaterEqual(times[1]-times[0],.1)
        for src in pool.addresses:
            times=[t for t,s,a in transmissions if s==src]
            self.assertTrue(all(b-a>=.01 for a,b in zip(times,times[1:])))


if __name__=='__main__':unittest.main(verbosity=2)
