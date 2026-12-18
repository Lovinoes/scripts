"""Independent Python processes with disjoint pixel and source partitions."""
import multiprocessing
import os
import queue
import signal
import time

from pixelpings import write_report


def plan_partitions(targets, pool, workers, processes):
    if not 2<=processes<=32 or not 1<=workers<=256:
        raise ValueError('Prozesse 2..32 und Worker 1..256 verwenden.')
    if processes>min(workers,pool.count,pool.rate,len(targets)):
        raise ValueError('Jeder Prozess braucht mindestens einen Worker, ein /64, einen Pixel und 1 pps.')
    sources=[pool.addresses[i::processes] for i in range(processes)]
    rates=[pool.rate*len(a)//pool.count for a in sources]
    remainder=pool.rate-sum(rates)
    order=sorted(range(processes),key=lambda i:(pool.rate*len(sources[i]))%pool.count,reverse=True)
    for i in order[:remainder]:rates[i]+=1
    if any(r<1 or r>len(a)*100 for r,a in zip(rates,sources)):
        raise ValueError('Zu viele Prozesse fuer diese Rate.')
    return [{'targets':targets[i::processes], 'addresses':sources[i],
             'networks':list(map(str,pool.source_nets)), 'rate':rates[i],
             'workers':workers//processes+(i<workers%processes)} for i in range(processes)]


def run_partition(index, config, retry_delay, stop, messages):
    # Ctrl+C is handled by the parent, which stops every child together.
    signal.signal(signal.SIGINT,signal.SIG_IGN)
    from pixelpings import SourcePool, checksum
    from pixelpings_monitor import CanvasMonitor
    from pixelpings_queue import run_queue
    monitor=None
    try:
        pool=SourcePool.from_partition(config['rate'],config['networks'],config['addresses'])
        monitor=CanvasMonitor(config['targets'])
        monitor.start()
        def publish(status):
            try:messages.put_nowait(('status',index,status))
            except queue.Full:pass
        run_queue(pool,monitor,config['workers'],retry_delay,None,
                  {'process_index':index,'pid':os.getpid()},checksum,stop,publish)
    except Exception as error:
        messages.put(('error',index,str(error)),timeout=2)
        stop.set()
        raise
    finally:
        if monitor is not None:monitor.close()


def aggregate(statuses, metadata, total_pixels):
    values=list(statuses.values())
    sent=sum(s['sent'] for s in values)
    replies=sum(s['echo_replies'] for s in values)
    visible=sum(s['canvas']['visible_pixels'] for s in values)
    return {**metadata,'mode':'multiprocess_queue',
            'ready_processes':len(values),'sent':sent,'echo_replies':replies,
            'echo_success_percent':round(100*replies/sent,2) if sent else 0,
            'actual_pps':round(sum(s['actual_pps'] for s in values),2),
            'confirmed_changes_per_second':round(sum(s['confirmed_changes_per_second'] for s in values),2),
            'canvas':{'visible_pixels':visible,'total_pixels':total_pixels,
                      'visible_percent':round(100*visible/total_pixels,2)},
            'queue':{k:sum(s['queue'][k] for s in values) for k in ('queued','inflight','retry_wait')},
            'process_status':{str(i):s for i,s in statuses.items()}}


def run_multi(partitions,retry_delay,report,metadata,worker_target=run_partition):
    ctx=multiprocessing.get_context('spawn')
    stop=ctx.Event()
    messages=ctx.Queue(maxsize=len(partitions)*8)
    children=[]
    statuses={}
    failure=None
    interrupted=False
    total_pixels=sum(len(p['targets']) for p in partitions)
    def consume(message):
        nonlocal failure
        kind,index,data=message
        if kind=='error':failure=f'Prozess {index+1}: {data}'
        else:statuses[index]=data
    try:
        for i,config in enumerate(partitions):
            child=ctx.Process(target=worker_target,args=(i,config,retry_delay,stop,messages),name=f'pixelpings-{i+1}')
            child.start()
            children.append(child)
        print(f'{len(children)} getrennte Python-Prozesse gestartet; Gesamtrate {metadata["requested_pps"]} pps.',flush=True)
        last_output=0
        while not stop.is_set():
            try:consume(messages.get(timeout=.2))
            except queue.Empty:pass
            while True:
                try:consume(messages.get_nowait())
                except queue.Empty:break
            if failure:raise RuntimeError(failure)
            for i,child in enumerate(children):
                if child.exitcode is not None and not stop.is_set():
                    raise RuntimeError(f'Prozess {i+1} unerwartet beendet (Exit {child.exitcode}).')
            now=time.monotonic()
            if now-last_output>=1:
                result=aggregate(statuses,metadata,total_pixels)
                print(f'Prozesse {len(statuses)}/{len(children)} | Queue {result["queue"]["queued"]}'
                      f' | TX {result["actual_pps"]:.0f} pps ({result["sent"]} gesamt)'
                      f' | RX {result["echo_replies"]} ({result["echo_success_percent"]:.1f}%)'
                      f' | bestaetigte Pixelaenderungen {result["confirmed_changes_per_second"]:.1f}/s'
                      f' | sichtbar {result["canvas"]["visible_pixels"]}/{total_pixels}',flush=True)
                if report:write_report(report,result)
                last_output=now
    except KeyboardInterrupt:
        interrupted=True
    finally:
        stop.set()
        deadline=time.monotonic()+3
        for child in children:child.join(timeout=max(0,deadline-time.monotonic()))
        for child in children:
            if child.is_alive():child.terminate()
        for child in children:child.join(timeout=2)
        while True:
            try:consume(messages.get_nowait())
            except queue.Empty:break
        if report and statuses:
            result=aggregate(statuses,metadata,total_pixels)
            result['stopped']=True
            write_report(report,result)
        messages.close()
        messages.join_thread()
    if failure:raise RuntimeError(failure)
    if not interrupted and any(c.exitcode not in (0,None) for c in children):
        raise RuntimeError('Ein Senderprozess wurde fehlerhaft beendet.')
    return 130 if interrupted else 0
