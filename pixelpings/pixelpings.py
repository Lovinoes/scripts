#!/usr/bin/env python3
"""Draw images, text or solid rectangles with paced senders and persistent /64 sources."""
import argparse
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import sys
import threading
import time

IPV6_HDRINCL = 36  # Linux UAPI /usr/include/linux/in6.h


def parse_color(value):
    value = value.removeprefix('#')
    if not re.fullmatch(r'[0-9a-fA-F]{6}', value):
        raise argparse.ArgumentTypeError('Farbe als RRGGBB oder #RRGGBB angeben.')
    return value.lower()


def target_network(prefix):
    if '/' not in prefix:
        prefix = prefix.rstrip(':')+'::/64'
    network = ipaddress.IPv6Network(prefix, strict=True)
    if network.prefixlen != 64:
        raise ValueError('Das Zielpraefix muss /64 sein.')
    return network


def write_report(path, data):
    temporary = path.with_name(path.name+f'.tmp-{os.getpid()}')
    temporary.write_text(json.dumps(data, indent=2)+'\n')
    temporary.replace(path)


def open_echo_socket():
    rx = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6)
    try:
        # A burst of replies must fit even while concurrent senders hold the GIL.
        # This is per socket and does not change the host's sysctl limits.
        try:
            rx.setsockopt(socket.SOL_SOCKET, getattr(socket, 'SO_RCVBUFFORCE', 33), 16*1024*1024)
        except PermissionError:
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16*1024*1024)
        rx.setsockopt(socket.SOL_SOCKET, getattr(socket, 'SO_RXQ_OVFL', 40), 1)
        rx.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_RECVPKTINFO, 1)
        # ICMP6_FILTER uses a native-order bitset; keep only Echo Replies.
        mask = [0xffffffff]*8
        mask[129//32] &= ~(1 << (129 % 32))
        rx.setsockopt(socket.IPPROTO_ICMPV6, 1, struct.pack('=8I', *mask))
        rx.settimeout(0.2)
    except BaseException:
        rx.close()
        raise
    return rx


def load_image_targets(path, x, y, prefix, width=None, color=None, background=None):
    from PIL import Image, ImageOps
    target_network(prefix)
    with Image.open(path) as original:
        if original.format not in ('PNG', 'JPEG'):
            raise ValueError('--image erwartet eine PNG- oder JPEG-Datei.')
        original = ImageOps.exif_transpose(original)
        w, h = original.size
        if width is not None:
            if not 1 <= width <= 1920:
                raise ValueError('--width muss zwischen 1 und 1920 liegen.')
            w, h = width, max(1, round(h * width / w))
        if x < 0 or y < 0 or x+w > 1920 or y+h > 1080:
            raise ValueError(f'Bild mit {w}x{h} passt ab ({x}, {y}) nicht auf 1920x1080. --width verkleinern.')
        picture = original.convert('RGBA')
        if picture.size != (w, h):
            picture = picture.resize((w, h), Image.Resampling.LANCZOS)
    return picture_targets(picture, x, y, prefix, color, background)


def load_text_targets(text, x, y, prefix, font_size=12, color=None, background=None):
    from PIL import Image, ImageDraw, ImageFont
    if not text.strip():
        raise ValueError('--text darf nicht leer sein.')
    if len(text)>10000 or not 1<=font_size<=256:
        raise ValueError('Text maximal 10000 Zeichen; Schriftgroesse 1..256 verwenden.')
    font_path = Path(__file__).with_name('fonts')/'DejaVuSans.ttf'
    if not font_path.is_file():
        font_path = Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
    font = ImageFont.truetype(str(font_path), font_size)
    probe = ImageDraw.Draw(Image.new('RGBA', (1, 1)))
    left, top, right, bottom = probe.multiline_textbbox((0, 0), text, font=font, spacing=2)
    w, h = max(1, math.ceil(right-left)), max(1, math.ceil(bottom-top))
    if x<0 or y<0 or x+w>1920 or y+h>1080:
        raise ValueError(f'Text mit {w}x{h} passt ab ({x}, {y}) nicht auf 1920x1080.')
    picture = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    rgb = tuple(bytes.fromhex(parse_color(color or '000000')))+(255,)
    ImageDraw.Draw(picture).multiline_text((-left, -top), text, font=font, fill=rgb, spacing=2)
    return picture_targets(picture, x, y, prefix, background=background)


def picture_targets(picture, x, y, prefix, color=None, background=None):
    network = target_network(prefix)
    w, h = picture.size
    override = int(parse_color(color), 16) if color is not None else None
    bg = bytes.fromhex(parse_color(background)) if background is not None else None
    result = []
    for row in range(h):
        for col in range(w):
            r, g, b, a = picture.getpixel((col, row))
            # Without a background keep the existing binary alpha mask.
            if bg is None and a < 128:
                continue
            rgb = override if override is not None else (r << 16 | g << 8 | b)
            if bg is not None:
                # Color override applies to the foreground, not the background.
                foreground = rgb.to_bytes(3, 'big')
                rgb = int.from_bytes(bytes((fg*a+back*(255-a)+127)//255
                                           for fg, back in zip(foreground, bg)), 'big')
            coordinates = int(ipaddress.IPv6Address(f'::{x+col}:{y+row}:0:0'))
            result.append(str(ipaddress.IPv6Address(int(network.network_address) | coordinates | rgb << 8)))
    if not result:
        raise ValueError('Das Bild enthaelt keine Pixel mit Alpha >= 128.')
    return result, (w, h)


def load_solid_targets(x, y, width, height, prefix, color):
    if width is None or height is None or width<1 or height<1:
        raise ValueError('Einfarbige Flaechen erfordern --width und --height, jeweils mindestens 1.')
    if x<0 or y<0 or x+width>1920 or y+height>1080:
        raise ValueError('Das Rechteck muss auf die 1920x1080-Leinwand passen.')
    network=target_network(prefix)
    rgb=parse_color(color)
    targets=[]
    for py in range(y,y+height):
        for px in range(x,x+width):
            suffix=int(ipaddress.IPv6Address(f'::{px}:{py}:{rgb[:4]}:{rgb[4:]}00'))
            targets.append(str(ipaddress.IPv6Address(int(network.network_address)|suffix)))
    return targets,(width,height)


def add_margin(targets, x, y, dimensions, prefix, background, margin):
    if margin == 0:
        return targets
    if margin < 0 or background is None:
        raise ValueError('--margin muss positiv sein und erfordert --background.')
    w, h = dimensions
    if x-margin < 0 or y-margin < 0 or x+w+margin > 1920 or y+h+margin > 1080:
        raise ValueError('Bild inklusive Rand passt nicht auf 1920x1080. --x/--y bezeichnen weiterhin die Motivposition; bei --margin 20 muessen beide mindestens 20 sein.')
    network = target_network(prefix)
    rgb = parse_color(background)
    result = list(targets)
    for py in range(y-margin, y+h+margin):
        for px in range(x-margin, x+w+margin):
            if x <= px < x+w and y <= py < y+h:
                continue
            suffix = int(ipaddress.IPv6Address(f'::{px}:{py}:{rgb[:4]}:{rgb[4:]}00'))
            result.append(str(ipaddress.IPv6Address(int(network.network_address)|suffix)))
    return result


def checksum(data):
    if len(data)%2:
        data += b'\0'
    total = sum(struct.unpack('!'+str(len(data)//2)+'H',data))
    while total>>16:
        total=(total & 65535)+(total>>16)
    return (~total)&65535


class SourcePool:
    def __init__(self, rate, source_net):
        if not 1<=rate<=50000:
            raise ValueError('Gesamtrate 1..50000 verwenden.')
        parts=str(source_net).split(',')
        if any(not part.strip() for part in parts):
            raise ValueError('--source-prefix enthaelt einen leeren Listeneintrag.')
        self.source_nets=list(dict.fromkeys(ipaddress.IPv6Network(part.strip(),strict=True) for part in parts))
        for i, network in enumerate(self.source_nets):
            if network.prefixlen>64:
                raise ValueError('Jedes IPv6-Quellnetz muss mindestens ein /64 enthalten.')
            if any(network.overlaps(other) for other in self.source_nets[:i]):
                raise ValueError('Quellnetze duerfen sich nicht ueberlappen; exakte Duplikate werden zusammengefasst.')
        self.source_prefix=','.join(map(str,self.source_nets))
        self.rate = rate
        self.per_source_rate = 100
        self.count = max(len(self.source_nets),math.ceil(rate / self.per_source_rate))
        capacities=[1 << (64-network.prefixlen) for network in self.source_nets]
        if self.count>sum(capacities):
            raise ValueError('Die Quellpraefixe enthalten insgesamt nicht genug verschiedene /64 fuer die angeforderte Rate.')
        selected = [set() for _ in self.source_nets]
        self.source_counts={str(network):0 for network in self.source_nets}
        self.addresses = []
        while len(self.addresses) < self.count:
            for i,network in enumerate(self.source_nets):
                if len(self.addresses)==self.count:break
                if len(selected[i])==capacities[i]:continue
                subnet=secrets.randbelow(capacities[i])
                while subnet in selected[i]:subnet=secrets.randbelow(capacities[i])
                selected[i].add(subnet)
                self.addresses.append(ipaddress.IPv6Address(int(network.network_address)
                                      + (subnet << 64) + secrets.randbelow((1 << 64)-1)+1).packed)
                self.source_counts[str(network)]+=1
        self._init_pacing()

    @classmethod
    def from_partition(cls, rate, networks, addresses):
        if not addresses or not 1<=rate<=min(50000,100*len(addresses)):
            raise ValueError('Ungueltige Quellpartition oder Rate.')
        self=cls.__new__(cls)
        self.source_nets=[ipaddress.IPv6Network(n) for n in networks]
        self.source_prefix=','.join(map(str,self.source_nets))
        self.addresses=list(addresses)
        if len({a[:8] for a in self.addresses})!=len(self.addresses):
            raise ValueError('Doppelte /64 in Quellpartition.')
        self.source_counts={str(n):sum(ipaddress.IPv6Address(a) in n for a in addresses) for n in self.source_nets}
        if sum(self.source_counts.values())!=len(addresses):raise ValueError('Quelle ausserhalb der Partition.')
        self.rate=rate
        self.per_source_rate=100
        self.count=len(addresses)
        self._init_pacing()
        return self

    def _init_pacing(self):
        self.cursor = 0
        self.locks = [threading.Lock() for _ in self.addresses]
        self.next_source = [0.0] * self.count
        self.global_lock = threading.Lock()
        self.next_global = 0.0

    def assign(self, count):
        indices = [(self.cursor+i) % self.count for i in range(count)]
        self.cursor = (self.cursor+count) % self.count
        return indices

    def wait_global(self, cancelled):
        with self.global_lock:
            due = max(self.next_global, time.monotonic())
            self.next_global = due + 1/self.rate
        return not cancelled.wait(max(0, due-time.monotonic()))


def prepare(targets, pool):
    nonce, identifier = secrets.token_bytes(16), secrets.randbelow(65535)+1
    packets, sources, remote = [], [], []
    assignments = pool.assign(len(targets))
    for index, target in enumerate(targets):
        src = pool.addresses[assignments[index]]
        dst = ipaddress.IPv6Address(target).packed
        payload = nonce+struct.pack('!I',index)+secrets.token_bytes(36)
        icmp = struct.pack('!BBHHH',128,0,0,identifier,index & 65535)+payload
        value = checksum(src+dst+struct.pack('!I3xB',len(icmp),58)+icmp)
        icmp = icmp[:2]+struct.pack('!H',value)+icmp[4:]
        packets.append(struct.pack('!IHBB16s16s',6<<28,len(icmp),58,64,src,dst)+icmp)
        sources.append(src)
        remote.append(dst)
    return nonce,identifier,packets,sources,remote,assignments


def receive_index(data, ancillary, address, nonce, identifier, sources, remote):
    if len(data)!=64 or data[0:2]!=b'\x81\0' or data[8:24]!=nonce:
        return None
    if struct.unpack_from('!H',data,4)[0]!=identifier:
        return None
    index=struct.unpack_from('!I',data,24)[0]
    if index>=len(sources) or struct.unpack_from('!H',data,6)[0]!=(index & 65535):
        return None
    if ipaddress.IPv6Address(address[0]).packed!=remote[index]:
        return None
    destination=next((v[:16] for level,kind,v in ancillary
                      if level==socket.IPPROTO_IPV6 and kind==socket.IPV6_PKTINFO),None)
    return index if destination==sources[index] else None


def send_once(targets, rate, wait=2.0, monitor=None, round_number=1, workers=8, pool=None, only_missing=False):
    if only_missing and monitor is None:
        raise ValueError('Farbabgleich erfordert einen Leinwand-Monitor.')
    if sys.platform!='linux' or os.geteuid()!=0:
        raise RuntimeError('Der Versand benoetigt Linux und root/CAP_NET_RAW.')
    if not 1<=workers<=256 or not 1<=rate<=50000:
        raise ValueError('Workers 1..256 und Gesamtrate 1..50000 verwenden.')
    if pool is None or pool.rate != rate:raise ValueError('SourcePool fehlt oder Rate passt nicht.')
    nonce,identifier,packets,sources,remote,assignments=prepare(targets,pool)
    sent_times=[0]*len(targets)
    received, sent, errors, rtts = set(), set(), {}, []
    stop=threading.Event()
    receiver_errors=[]
    duplicate_count=[0]
    socket_drops=[0]
    reader=None
    senders=[]
    tx_sockets=[]
    send_cancel=threading.Event()
    allocation=threading.Lock()
    next_index=0
    sender_errors=[]
    skipped=set()
    cancelled=False
    rx=open_echo_socket()
    try:
        for _ in range(min(workers,len(targets))):
            tx=socket.socket(socket.AF_INET6,socket.SOCK_RAW,socket.IPPROTO_RAW)
            tx_sockets.append(tx)
            tx.setsockopt(socket.IPPROTO_IPV6,IPV6_HDRINCL,1)
            tx.settimeout(1)
        def listen():
            try:
                while not stop.is_set():
                    try:
                        data,ancillary,flags,address=rx.recvmsg(4096,128)
                    except socket.timeout:
                        continue
                    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):continue
                    for level,kind,value in ancillary:
                        if level==socket.SOL_SOCKET and kind==getattr(socket,'SO_RXQ_OVFL',40):
                            socket_drops[0]=max(socket_drops[0],struct.unpack('=I',value[:4])[0])
                    index=receive_index(data,ancillary,address,nonce,identifier,sources,remote)
                    if index is None or not sent_times[index]:continue
                    if index in received:
                        duplicate_count[0]+=1
                    else:
                        received.add(index)
                        rtts.append((time.monotonic_ns()-sent_times[index])/1e6)
            except Exception as error:
                receiver_errors.append(str(error))
        reader=threading.Thread(target=listen,daemon=True)
        reader.start()
        if monitor:monitor.begin_round()
        started=time.monotonic()
        previous_time=started
        previous_sent=0
        previous_events=monitor.measure().get('confirmed_events_total',0) if monitor else 0
        def live(force=False):
            nonlocal previous_time,previous_sent,previous_events
            now=time.monotonic()
            elapsed=now-previous_time
            if not force and elapsed<1:return
            success=len(received & sent)
            pps=(len(sent)-previous_sent)/elapsed if elapsed>0 else 0
            line=(f'Runde {round_number} | TX {len(sent)}/{len(targets)} | {pps:.0f} pps '
                  f'| RX {success} ({100*success/len(sent) if sent else 0:.1f}%)')
            if only_missing:line+=f' | inzwischen passend: {len(skipped)} uebersprungen'
            if monitor:
                try:
                    view=monitor.measure()
                    events=view['confirmed_events_total']
                    confirmed_pps=(events-previous_events)/elapsed if elapsed>0 else 0
                    line+=(f' | bestaetigte Pixelaenderungen {confirmed_pps:.1f}/s '
                           f'| sichtbar {view["visible_pixels"]}/{view["total_pixels"]} ({view["visible_percent"]:.1f}%)')
                    previous_events=events
                except RuntimeError as error:
                    line+=' | Leinwand-Messung nicht verfuegbar: '+str(error)
            if socket_drops[0]:line+=f' | RX-Queue-Verluste {socket_drops[0]}'
            print(('\r'+line+'\x1b[K') if sys.stdout.isatty() else line,
                  end='' if sys.stdout.isatty() else '\n',flush=True)
            previous_time=now;previous_sent=len(sent)
        def transmit(tx):
            nonlocal next_index
            try:
                while not send_cancel.is_set():
                    with allocation:
                        if next_index>=len(packets):return
                        index=next_index;next_index+=1
                    if only_missing and not monitor.needs_paint(targets[index]):
                        skipped.add(index)
                        continue
                    source_index=assignments[index]
                    with pool.locks[source_index]:
                        if send_cancel.wait(max(0,pool.next_source[source_index]-time.monotonic())):return
                        if not pool.wait_global(send_cancel):return
                        if only_missing and not monitor.needs_paint(targets[index]):
                            skipped.add(index)
                            continue
                        sent_times[index]=time.monotonic_ns()
                        try:
                            length=tx.sendto(packets[index],(targets[index],0,0,0))
                            if length!=len(packets[index]):raise OSError('Incomplete packet send')
                            sent.add(index)
                        except OSError as error:
                            sent_times[index]=0
                            with allocation:
                                key=str(error);errors[key]=errors.get(key,0)+1
                                fatal=not sent or sum(errors.values())>=10
                            if fatal:raise RuntimeError('Versandfehler: '+key)
                        finally:
                            pool.next_source[source_index]=time.monotonic()+1/pool.per_source_rate
            except Exception as error:
                sender_errors.append(str(error));send_cancel.set()
        try:
            for tx in tx_sockets:
                thread=threading.Thread(target=transmit,args=(tx,),daemon=True)
                senders.append(thread);thread.start()
            while any(thread.is_alive() for thread in senders):
                if receiver_errors:raise RuntimeError('Empfang fehlgeschlagen: '+receiver_errors[0])
                live();time.sleep(0.02)
        except KeyboardInterrupt:
            cancelled=True;send_cancel.set()
        finally:
            send_cancel.set()
            for thread in senders:thread.join(timeout=2)
        if sender_errors:raise RuntimeError(sender_errors[0])
        send_finished=time.monotonic()
        until=send_finished+wait
        while not cancelled and time.monotonic()<until and len(received & sent)<len(sent):
            live()
            time.sleep(0.02)
        stop.set();reader.join(timeout=1)
        if receiver_errors:raise RuntimeError('Empfang fehlgeschlagen: '+receiver_errors[0])
        replies=len(received & sent)
        duration=send_finished-started
        stamps=sorted(sent_times[i] for i in sent)
        actual_rate=(len(stamps)-1)*1e9/(stamps[-1]-stamps[0]) if len(stamps)>1 else None
        result={'requested_pps':rate,'actual_pps':round(actual_rate,2) if actual_rate is not None else None,
                'source_prefix':pool.source_prefix,'source_prefixes':list(map(str,pool.source_nets)),
                'source_64s_per_prefix':pool.source_counts,'unique_source_64s':len({sources[i][:8] for i in sent}),
                'source_pool_size':pool.count,'pps_per_source_limit':pool.per_source_rate,
                'workers':len(tx_sockets),
                'sent':len(sent),'echo_replies':replies,
                'skipped_now_matching':len(skipped),
                'echo_success_percent':round(100*replies/len(sent),2) if sent else 0,
                'unanswered':len(sent)-replies,'send_errors':errors,'duplicate_replies':duplicate_count[0],
                'send_seconds':round(duration,3),'reply_grace_seconds':wait,'interrupted':cancelled,
                'receive_buffer_bytes':rx.getsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF),
                'receive_queue_drops_reported':socket_drops[0]}
        if rtts:
            rtts.sort()
            result['rtt_ms']={'min':round(rtts[0],3),'mean':round(sum(rtts)/len(rtts),3),
                              'p95':round(rtts[max(0,math.ceil(.95*len(rtts))-1)],3)}
        if monitor:
            time.sleep(0.3)
            try:result['canvas']=monitor.measure()
            except RuntimeError as error:result['canvas_error']=str(error)
        live(force=True)
        if sys.stdout.isatty():print(flush=True)
        return result
    finally:
        send_cancel.set()
        for thread in senders:thread.join(timeout=2)
        stop.set()
        if reader:reader.join(timeout=1)
        for tx in tx_sockets:tx.close()
        rx.close()


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--x',type=int,required=True,help='Motivposition links (ohne Rand)')
    parser.add_argument('--y',type=int,required=True,help='Motivposition oben (ohne Rand)')
    parser.add_argument('--color',type=parse_color,help='RRGGBB; ohne Bild/Text ein Rechteck mit --width und --height zeichnen')
    parser.add_argument('--background',type=parse_color,help='Bild-/Texttransparenz mit RRGGBB fuellen, z.B. ffffff fuer Weiss')
    parser.add_argument('--margin',type=int,default=0,help='Aussenrand in Pixeln mit --background; x/y bleiben Motivposition')
    content=parser.add_mutually_exclusive_group()
    content.add_argument('--image',type=Path,help='PNG- oder JPEG-Datei zeichnen')
    content.add_argument('--text',help='Text statt Bild zeichnen (Standardfarbe Schwarz)')
    parser.add_argument('--font-size',type=int,default=12,help='Schriftgroesse fuer --text in Pixeln (Standard 12)')
    parser.add_argument('--width',type=int,help='Bild proportional skalieren oder Breite einer einfarbigen Flaeche')
    parser.add_argument('--height',type=int,help='Hoehe einer einfarbigen Flaeche (ohne --image/--text)')
    parser.add_argument('--rate','--pps',dest='rate',type=int,default=90,help='Gesamt-Pings/s, 1 bis 50000')
    parser.add_argument('--workers',type=int,default=8,help='Parallele Sender, 1 bis 256 (Standard 8)')
    parser.add_argument('--processes',type=int,default=1,help='Unabhaengige Python-Prozesse im Queue-Modus, 1..32; Rate und Worker gelten insgesamt')
    parser.add_argument('--prefix',default='2001:678:ed0:1225::/64')
    parser.add_argument('--source-prefix',required=True,help='Eigenes IPv6-Quellnetz oder kommaseparierte Liste; --rate gilt insgesamt')
    parser.add_argument('--limit',type=int,help='Optional nur die ersten N sichtbaren Pixel zeichnen')
    parser.add_argument('--wait',type=float,default=2,help='Antwortwartezeit am Ende in Sekunden')
    parser.add_argument('--benchmark',action='store_true',help='Optional Sichtbarkeit auf der oeffentlichen Pixelpings-Leinwand messen')
    parser.add_argument('--only-missing',action='store_true',help='Nur abweichende Pixel senden; aktiviert den Leinwand-Monitor')
    parser.add_argument('--repaint-all',action='store_true',help='Auch mit --benchmark alle Pixel erneut senden')
    parser.add_argument('--send',action='store_true',help='Versand starten; ohne diesen Schalter nur Plan')
    parser.add_argument('--loop',action='store_true',help='Nach dem letzten Pixel wieder beim ersten beginnen, bis Strg+C')
    parser.add_argument('--rounds',type=int,default=0,help='Loop nach N Runden beenden (0 = unbegrenzt)')
    parser.add_argument('--retry-delay',type=float,default=2,help='Queue: fehlende Pixel nach mindestens N Sekunden erneut einreihen (0.1..60)')
    parser.add_argument('--report',type=Path,help='Ergebnis zusaetzlich als JSON speichern')
    args=parser.parse_args(argv)
    solid=args.color is not None and args.image is None and args.text is None
    if args.image is None and args.text is None and not solid:
        parser.error('--image, --text oder --color mit --width und --height angeben. Es gibt kein Standardmotiv.')
    if args.only_missing and args.repaint_all:
        parser.error('--only-missing und --repaint-all schliessen sich aus.')
    if args.only_missing:args.benchmark=True
    only_missing=args.benchmark and not args.repaint_all
    if not .1<=args.retry_delay<=60:parser.error('--retry-delay muss zwischen 0.1 und 60 liegen.')
    continuous=args.loop and only_missing and not args.rounds
    if not 1<=args.processes<=32:parser.error('--processes muss zwischen 1 und 32 liegen.')
    if args.processes>1 and not continuous:
        parser.error('--processes > 1 erfordert --loop und --benchmark/--only-missing, ohne --rounds/--repaint-all.')
    if args.margin<0 or (args.margin and args.background is None):
        parser.error('--margin muss mindestens 0 sein und erfordert --background.')
    if not 1<=args.rate<=50000 or (args.limit is not None and args.limit<1) or not 0<=args.wait<=30:
        parser.error('Rate 1..50000, Limit mindestens 1 und Wartezeit 0..30 verwenden.')
    if solid and (args.width is None or args.height is None):
        parser.error('--color ohne --image/--text erfordert --width und --height fuer eine einfarbige Flaeche.')
    if args.height is not None and not solid:
        parser.error('--height ist nur fuer einfarbige Flaechen mit --color ohne --image/--text verfuegbar.')
    if args.width is not None and args.image is None and not solid:
        parser.error('--width erfordert --image oder --color fuer eine einfarbige Flaeche.')
    if not 1<=args.font_size<=256:parser.error('--font-size muss zwischen 1 und 256 liegen.')
    if args.rounds<0 or (args.rounds and not args.loop):
        parser.error('--rounds muss mindestens 0 sein und erfordert --loop.')
    if not 1<=args.workers<=256:parser.error('--workers muss zwischen 1 und 256 liegen.')
    try:pool=SourcePool(args.rate,args.source_prefix)
    except ValueError as exc:parser.error(str(exc))
    try:
        if solid:
            targets, dimensions=load_solid_targets(args.x,args.y,args.width,args.height,args.prefix,args.color)
        elif args.text is not None:
            targets, dimensions=load_text_targets(args.text,args.x,args.y,args.prefix,args.font_size,args.color,args.background)
        elif args.image:
            targets, dimensions=load_image_targets(args.image,args.x,args.y,args.prefix,args.width,args.color,args.background)
        targets=add_margin(targets,args.x,args.y,dimensions,args.prefix,args.background,args.margin)
    except (ValueError, OSError, ImportError) as exc:
        parser.error(str(exc))
    targets=targets[:args.limit]
    if args.processes>1:
        from pixelpings_multi import plan_partitions
        try:partitions=plan_partitions(targets,pool,args.workers,args.processes)
        except ValueError as exc:parser.error(str(exc))
    if args.benchmark and ipaddress.IPv6Address(targets[0]) not in ipaddress.IPv6Network('2001:678:ed0:1225::/64'):
        parser.error('--benchmark ist nur fuer die oeffentliche Pixelpings-Leinwand verfuegbar.')
    print(f'{len(targets)} Pixel ab ({args.x}, {args.y}), maximal {args.rate} Pings/s insgesamt.',flush=True)
    print(f'Bildgroesse {dimensions[0]}x{dimensions[1]}, Farbe: '+
          (f'#{args.color}' if args.color else ('#000000' if args.text is not None else 'Bildfarben')),flush=True)
    if args.text is not None:print(f'Text: DejaVu Sans, {args.font_size}px Schriftgroesse.',flush=True)
    if solid:print('Motiv: einfarbiges Rechteck.',flush=True)
    if args.background:print(f'Bildhintergrund #{args.background} (inklusive transparenter Pixel).',flush=True)
    if args.margin:print(f'Aussenrand {args.margin}px: Gesamtflaeche {dimensions[0]+2*args.margin}x{dimensions[1]+2*args.margin} ab ({args.x-args.margin}, {args.y-args.margin}).',flush=True)
    if only_missing:print('Farbabgleich aktiv: nur abweichende Pixel senden.',flush=True)
    print(f'{pool.count} feste /64 aus {pool.source_prefix}, maximal 100 Pings/s je Quelle, '
          f'{args.workers} parallele Sender.',flush=True)
    if len(pool.source_nets)>1:
        print('Verteilung: '+', '.join(f'{net}: {count} /64' for net,count in pool.source_counts.items()),flush=True)
    if args.processes>1:
        print(f'{args.processes} Prozesse; '+', '.join(f'P{i+1}: {p["rate"]} pps / {p["workers"]} Worker / {len(p["targets"])} Pixel' for i,p in enumerate(partitions)),flush=True)
    if continuous:print(f'Loop: kontinuierliche Queue, Retry fruehestens nach {args.retry_delay:g}s. Strg+C stoppt.',flush=True)
    elif args.loop:print(f'Loop: {args.rounds or "unbegrenzt"} Runden. Strg+C stoppt.',flush=True)
    if not args.send:
        print('Plan ohne Versand. Zum Zeichnen --send hinzufuegen.')
        return 0
    if args.processes>1:
        from pixelpings_multi import run_multi
        return run_multi(partitions,args.retry_delay,args.report,
                         {'x':args.x,'y':args.y,'dimensions':dimensions,'image':str(args.image) if args.image else None,
                          'text':args.text,'color':args.color,'background':args.background,'margin':args.margin,
                          'source_prefix':pool.source_prefix,'source_64s_per_prefix':pool.source_counts,
                          'requested_pps':args.rate,'workers':args.workers,'processes':args.processes})
    monitor=None
    try:
        if args.benchmark:
            from pixelpings_monitor import CanvasMonitor
            monitor=CanvasMonitor(targets);monitor.start()
        print('Echo-Erfolg ist keine Bestaetigung, dass ein Pixel gezeichnet wurde.',flush=True)
        if continuous:
            from pixelpings_queue import run_queue
            run_queue(pool,monitor,args.workers,args.retry_delay,args.report,
                      {'x':args.x,'y':args.y,'dimensions':dimensions,'image':str(args.image) if args.image else None,
                       'text':args.text,'font_size':args.font_size if args.text is not None else None,
                       'solid':solid,
                       'color':args.color,'background':args.background,'margin':args.margin,'target_prefix':args.prefix},checksum)
            return 0
        round_number=total_sent=total_replies=total_errors=0
        run_started=time.monotonic()
        last_idle=0
        while True:
            pending=monitor.pending(targets) if only_missing else targets
            if not pending:
                now=time.monotonic()
                if now-last_idle>=5:
                    print(f'Bild vollstaendig passend: {len(targets)}/{len(targets)} | TX 0 pps | warte auf Aenderungen.',flush=True)
                    last_idle=now
                if not args.loop:return 0
                time.sleep(0.5)
                continue
            round_number+=1
            print(f'Runde {round_number}: {len(pending)} abweichende Pixel, {len(targets)-len(pending)} bereits passend.',flush=True)
            result=send_once(pending,args.rate,args.wait,monitor,round_number,workers=args.workers,pool=pool,only_missing=only_missing)
            total_sent+=result['sent'];total_replies+=result['echo_replies']
            total_errors+=sum(result['send_errors'].values())
            result.update({'x':args.x,'y':args.y,'color':args.color,'background':args.background,'margin':args.margin,'image':str(args.image) if args.image else None,
                           'text':args.text,'font_size':args.font_size if args.text is not None else None,
                           'solid':solid,
                           'dimensions':dimensions,'target_prefix':args.prefix,'round':round_number,
                           'only_missing':only_missing,'skipped_before_round':len(targets)-len(pending),
                           'loop':args.loop,'total_sent':total_sent,'total_echo_replies':total_replies,
                           'total_send_errors':total_errors,
                           'total_echo_success_percent':round(100*total_replies/total_sent,2) if total_sent else 0,
                           'elapsed_total_seconds':round(time.monotonic()-run_started,3)})
            print(f'Runde {round_number} beendet | Senderate {result["actual_pps"]} pps '
                  f'| Echo-Erfolg Runde {result["echo_success_percent"]}% '
                  f'| gesamt {total_replies}/{total_sent} ({result["total_echo_success_percent"]}%)',flush=True)
            if args.report:
                write_report(args.report,result)
            if result['interrupted']:return 130
            if not args.loop or (args.rounds and round_number>=args.rounds):return 0
    finally:
        if monitor:monitor.close()


if __name__=='__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        print('Fehler: '+str(error),file=sys.stderr)
        sys.exit(2)
