"""Continuous canvas repair with persistent sockets and bounded echo tracking."""
from collections import OrderedDict
import ipaddress
import secrets
import socket
import struct
import threading
import time

from pixelpings import IPV6_HDRINCL, open_echo_socket, write_report


def packet(src, dst, nonce, identifier, serial, checksum):
    payload = nonce + struct.pack('!Q', serial) + bytes(32)
    icmp = struct.pack('!BBHHH', 128, 0, 0, identifier, serial & 65535) + payload
    value = checksum(src + dst + struct.pack('!I3xB', len(icmp), 58) + icmp)
    icmp = icmp[:2] + struct.pack('!H', value) + icmp[4:]
    return struct.pack('!IHBB16s16s', 6 << 28, len(icmp), 58, 64, src, dst) + icmp


class EchoTracker:
    def __init__(self, nonce, identifier, timeout=5):
        self.nonce, self.identifier, self.timeout = nonce, identifier, timeout
        self.pending = OrderedDict()
        self.sent = self.replies = self.expired = self.drops = 0
        self.lock = threading.Lock()

    def expire(self, now):
        while self.pending and next(iter(self.pending.values()))[0] + self.timeout <= now:
            self.pending.popitem(last=False)
            self.expired += 1

    def receive(self, data, ancillary, address):
        if len(data) != 64 or data[:2] != b'\x81\0' or data[8:24] != self.nonce:
            return
        if struct.unpack_from('!H', data, 4)[0] != self.identifier:return
        serial = struct.unpack_from('!Q', data, 24)[0]
        if struct.unpack_from('!H', data, 6)[0] != (serial & 65535):return
        local = next((v[:16] for level, kind, v in ancillary
                      if level == socket.IPPROTO_IPV6 and kind == socket.IPV6_PKTINFO), None)
        remote = ipaddress.IPv6Address(address[0]).packed
        with self.lock:
            entry = self.pending.get(serial)
            if entry is not None and entry[1:] == (local, remote):
                del self.pending[serial]
                self.replies += 1

    def measure(self):
        with self.lock:
            self.expire(time.monotonic())
            return {'sent':self.sent, 'echo_replies':self.replies,
                    'echo_success_percent':round(100*self.replies/self.sent, 2) if self.sent else 0,
                    'echo_pending':len(self.pending), 'echo_expired':self.expired,
                    'receive_queue_drops_reported':self.drops}


def run_queue(pool, monitor, workers, retry_delay, report, metadata, checksum, stop_event=None, status_callback=None):
    """Use one queue item per pixel, fixed source pool, and no per-round setup."""
    if not 1 <= workers <= 256 or not 1 <= pool.rate <= 50000 or retry_delay < .1:
        raise ValueError('Invalid queue parameters')
    stop = stop_event if stop_event is not None else threading.Event()
    tracker = EchoTracker(secrets.token_bytes(16), secrets.randbelow(65535)+1)
    allocation = threading.Lock()
    errors, threads, sockets = [], [], []
    serial = 0
    rx = None
    monitor.enable_queue()

    def fail(error):
        with allocation:errors.append(str(error))
        stop.set()

    def listen():
        try:
            while not stop.is_set():
                try:data, ancillary, flags, address = rx.recvmsg(4096, 128)
                except socket.timeout:continue
                if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):continue
                for level, kind, value in ancillary:
                    if level == socket.SOL_SOCKET and kind == getattr(socket, 'SO_RXQ_OVFL', 40):
                        with tracker.lock:tracker.drops = max(tracker.drops, struct.unpack('=I', value[:4])[0])
                tracker.receive(data, ancillary, address)
        except Exception as error:fail(error)

    def transmit(tx):
        nonlocal serial
        try:
            while not stop.is_set():
                address = monitor.take_pixel(stop)
                if address is None:return
                try:
                    with allocation:
                        source_index = pool.assign(1)[0]
                        serial += 1
                        attempt = serial
                    with pool.locks[source_index]:
                        if stop.wait(max(0, pool.next_source[source_index]-time.monotonic())):return
                        if not pool.wait_global(stop):return
                        if not monitor.needs_paint(address):continue
                        src = pool.addresses[source_index]
                        dst = ipaddress.IPv6Address(address).packed
                        raw = packet(src, dst, tracker.nonce, tracker.identifier, attempt, checksum)
                        # Serialize registration with RX to count even immediate replies.
                        with tracker.lock:
                            now = time.monotonic()
                            tracker.expire(now)
                            tracker.pending[attempt] = (now, src, dst)
                            try:
                                length = tx.sendto(raw, (address, 0, 0, 0))
                                if length != len(raw):raise OSError('Incomplete packet send')
                                tracker.sent += 1
                            except Exception:
                                tracker.pending.pop(attempt, None)
                                raise
                            finally:
                                pool.next_source[source_index] = time.monotonic()+1/pool.per_source_rate
                finally:
                    monitor.finish_pixel(address, retry_delay)
        except Exception as error:fail(error)

    def publish(previous, previous_time):
        now = time.monotonic()
        current = tracker.measure()
        view = monitor.measure()
        queue = monitor.queue_status()
        elapsed = max(now-previous_time, .000001)
        current.update(metadata)
        current.update({'mode':'continuous_queue', 'source_prefix':pool.source_prefix,
                        'source_prefixes':list(map(str,pool.source_nets)),
                        'source_64s_per_prefix':pool.source_counts,
                        'source_pool_size':pool.count, 'pps_per_source_limit':pool.per_source_rate,
                        'requested_pps':pool.rate, 'workers':workers, 'retry_delay':retry_delay,
                        'actual_pps':round((current['sent']-previous[0])/elapsed, 2),
                        'confirmed_changes_per_second':round((view['confirmed_events_total']-previous[1])/elapsed, 2),
                        'canvas':view, 'queue':queue})
        if status_callback is not None:
            status_callback(current)
        else:print(f'Queue {queue["queued"]} | aktiv {queue["inflight"]} | Retry {queue["retry_wait"]}'
              f' | TX {current["actual_pps"]:.0f} pps ({current["sent"]} gesamt)'
              f' | RX {current["echo_replies"]} ({current["echo_success_percent"]:.1f}%)'
              f' | bestaetigte Pixelaenderungen {current["confirmed_changes_per_second"]:.1f}/s'
              f' | sichtbar {view["visible_pixels"]}/{view["total_pixels"]} ({view["visible_percent"]:.1f}%)', flush=True)
        if report:
            write_report(report, current)
        return (current['sent'], view['confirmed_events_total']), now

    try:
        rx = open_echo_socket()
        for _ in range(workers):
            tx = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_RAW)
            sockets.append(tx)
            tx.setsockopt(socket.IPPROTO_IPV6, IPV6_HDRINCL, 1)
            tx.settimeout(1)
        previous = (0, monitor.measure()['confirmed_events_total'])
        previous_time = time.monotonic()
        for target, args in [(listen, ())] + [(transmit, (tx,)) for tx in sockets]:
            thread = threading.Thread(target=target, args=args, daemon=True)
            threads.append(thread)
            thread.start()
        if status_callback is None:print('Kontinuierliche Queue aktiv. Keine Rundenpausen. Strg+C stoppt.', flush=True)
        while not stop.wait(1):
            previous, previous_time = publish(previous, previous_time)
        if errors:raise RuntimeError(errors[0])
        return tracker.measure()
    finally:
        stop.set()
        with monitor.condition:monitor.condition.notify_all()
        for thread in threads:thread.join(timeout=2)
        for tx in sockets:tx.close()
        if rx is not None:rx.close()
