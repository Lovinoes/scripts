"""Read-only Pixelpings SSE monitor. Counts visible targets independently of ICMP."""
import base64
from collections import deque
import heapq
import io
import ipaddress
import threading
import time
import urllib.request


def png_matches(png, targets):
    from PIL import Image
    with Image.open(io.BytesIO(png)) as image:
        if image.format != 'PNG' or image.size != (1920, 1080):
            raise ValueError('Unexpected canvas snapshot format or dimensions')
        rgb = image.convert('RGB').tobytes()
    return {idx for idx, color in targets.items() if rgb[idx*3:idx*3+3] == color}


class CanvasMonitor:
    def __init__(self, addresses):
        self.targets = {}
        self.address_indices = {}
        for address in addresses:
            parsed = ipaddress.IPv6Address(address)
            p = parsed.exploded.split(':')
            idx = int(p[5])*1920 + int(p[4])
            self.address_indices[address] = idx
            self.targets[idx] = parsed.packed[12:15]
        self.matches, self.confirmed = set(), set()
        self.confirmed_events_total = 0
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.queue_enabled = False
        self.queue = deque()
        self.queued, self.inflight, self.delayed = set(), set(), set()
        self.retries = []
        self.ready, self.stopped = threading.Event(), threading.Event()
        self.error, self.last_event = None, 0
        self.worker = threading.Thread(target=self._read, daemon=True)

    def start(self):
        self.worker.start()
        if not self.ready.wait(25):
            raise RuntimeError('Kein Leinwand-Snapshot fuer Benchmark erhalten.')
        self._check()

    def _check(self):
        if self.error:
            raise RuntimeError('Benchmark-Stream fehlgeschlagen: '+self.error)
        if time.monotonic()-self.last_event > 10:
            raise RuntimeError('Benchmark-Stream ist veraltet.')

    def _read(self):
        try:
            with urllib.request.urlopen('https://pixelpings.ffmuc.net/api/events', timeout=20) as response:
                kind = b''
                for raw in response:
                    if self.stopped.is_set():
                        break
                    line = raw.strip()
                    if line.startswith(b'event:'):
                        kind = line[6:].strip()
                    elif line.startswith(b'data:'):
                        payload = line[5:].strip()
                        if kind == b'snapshot':
                            matched = png_matches(base64.b64decode(payload), self.targets)
                            with self.lock:
                                self.matches = matched
                                self.last_event = time.monotonic()
                                if self.queue_enabled:
                                    for idx in self.targets:
                                        if idx not in matched:self._enqueue(idx)
                                self.condition.notify_all()
                            self.ready.set()
                        elif kind == b'px':
                            b = base64.b64decode(payload)
                            if len(b) % 6:
                                raise ValueError('Invalid pixel frame')
                            self.apply_pixels(b)
                        elif kind in (b'reset', b'fade'):
                            raise ValueError('Canvas reset/fade requires a fresh snapshot')
                        self.last_event = time.monotonic()
                if not self.stopped.is_set():
                    raise EOFError('Live stream closed')
        except Exception as error:
            self.error = str(error)
            self.ready.set()

    def begin_round(self):
        self._check()
        with self.lock:
            self.confirmed.clear()
            return len(self.matches)

    def apply_pixels(self, frame):
        if len(frame) % 6:
            raise ValueError('Invalid pixel frame')
        with self.condition:
            self.last_event = time.monotonic()
            for i in range(0, len(frame), 6):
                idx = int.from_bytes(frame[i:i+3], 'big')
                if idx not in self.targets:continue
                if frame[i+3:i+6] == self.targets[idx]:
                    self.matches.add(idx)
                    self.confirmed.add(idx)
                    self.confirmed_events_total += 1
                else:
                    self.matches.discard(idx)
                    if self.queue_enabled:self._enqueue(idx)
            self.condition.notify_all()

    def _enqueue(self, idx):
        # Called with the condition held. At most one work item per pixel.
        if idx not in self.queued and idx not in self.inflight and idx not in self.delayed:
            self.queued.add(idx)
            self.queue.append(idx)

    def enable_queue(self):
        self._check()
        with self.condition:
            self.queue_enabled = True
            self.index_addresses = {idx: address for address, idx in self.address_indices.items()}
            for idx in self.targets:
                if idx not in self.matches:self._enqueue(idx)
            self.condition.notify_all()

    def take_pixel(self, cancelled):
        with self.condition:
            while not cancelled.is_set():
                self._check()
                now = time.monotonic()
                while self.retries and self.retries[0][0] <= now:
                    _, idx = heapq.heappop(self.retries)
                    self.delayed.remove(idx)
                    if idx not in self.matches:self._enqueue(idx)
                while self.queue:
                    idx = self.queue.popleft()
                    self.queued.remove(idx)
                    if idx in self.matches:continue
                    self.inflight.add(idx)
                    return self.index_addresses[idx]
                delay = min(.2, max(0, self.retries[0][0]-now)) if self.retries else .2
                self.condition.wait(delay)
        return None

    def finish_pixel(self, address, retry_delay):
        with self.condition:
            idx = self.address_indices[address]
            self.inflight.remove(idx)
            if idx not in self.matches:
                self.delayed.add(idx)
                heapq.heappush(self.retries, (time.monotonic()+retry_delay, idx))
            self.condition.notify_all()

    def queue_status(self):
        with self.lock:
            return {'queued':len(self.queued), 'inflight':len(self.inflight), 'retry_wait':len(self.delayed)}

    def needs_paint(self, address):
        self._check()
        with self.lock:
            return self.address_indices[address] not in self.matches

    def pending(self, addresses):
        self._check()
        with self.lock:
            return [a for a in addresses if self.address_indices[a] not in self.matches]

    def measure(self, groups=None):
        self._check()
        with self.lock:
            result = {'visible_pixels': len(self.matches), 'total_pixels': len(self.targets),
                    'visible_percent': round(100*len(self.matches)/len(self.targets), 2),
                    'confirmed_changes': len(self.confirmed),
                    'confirmed_events_total': self.confirmed_events_total}
            if groups is not None:
                result['source_groups'] = {name: {'visible_pixels': len(self.matches & ids),
                                                 'confirmed_changes': len(self.confirmed & ids),
                                                 'total_pixels': len(ids)} for name, ids in groups.items()}
            return result

    def close(self):
        self.stopped.set()
