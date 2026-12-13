import argparse
import json
import queue
import socketserver
import socket
import logging
import threading
import time
import uuid
import psutil
from pathlib import Path
import numpy as np
import yaml
from threadpoolctl import threadpool_limits
from .detectors import CloudFP32Detector
from .transport import receive, send, encode

class CloudService:
    def __init__(self, detector, workers, capacity, preprocessing_version):
        if min(workers, capacity) < 1:
            raise ValueError('invalid capacity')
        self.detector, self.workers, self.capacity = detector, workers, capacity
        self.version = preprocessing_version
        self.jobs = queue.Queue(capacity)
        self.lock = threading.Lock()
        self.active = 0
        self.epoch = uuid.uuid4().hex
        self.sequence = 0
        self.cpu = 0.0
        threading.Thread(target=self.sample_cpu, daemon=True).start()
        self.completed = 0
        self.service_sum_ms = 0.0
        for _ in range(workers):
            threading.Thread(target=self.worker, daemon=True).start()

    def sample_cpu(self):
        while True:
            value = psutil.cpu_percent(interval=0.5)
            with self.lock:
                self.cpu = value

    def telemetry(self):
        with self.lock:
            self.sequence += 1
            return dict(epoch=self.epoch, sequence=self.sequence, u_c=self.cpu, q_c=self.jobs.qsize(), busy_workers=self.active,
                        workers=self.workers, completed=self.completed,
                        service_sum_ms=self.service_sum_ms)

    def worker(self):
        while True:
            vector, result, enqueued = self.jobs.get()
            dequeued = time.perf_counter()
            with self.lock:
                self.active += 1
            start = time.perf_counter()
            try:
                p = self.detector.predict_proba_one(vector)
                if not np.isfinite(p) or not 0 <= p <= 1:
                    raise ValueError('invalid probability')
                reply = dict(status='ok', prediction=int(p >= .5), probability_attack=p)
            except Exception as exc:
                reply = dict(status='error', error=str(exc))
            elapsed = (time.perf_counter()-start)*1000
            with self.lock:
                self.active -= 1
                self.completed += 1
                self.service_sum_ms += elapsed
            result.put((dict(reply, service_ms=elapsed),
                        (dequeued-enqueued)*1000, time.perf_counter()))
            self.jobs.task_done()

    def handle(self, payload):
        if payload.get('op') in ('health', 'probe'):
            return dict(status='ok', workers=self.workers, queue_capacity=self.capacity,
                        preprocessing_version=self.version, telemetry=self.telemetry())
        rid = payload.get('request_id')
        validation_start = time.perf_counter()
        try:
            if not isinstance(rid, str) or not rid or len(rid)>256:
                raise ValueError('invalid request_id')
            if 'label' in payload or 'true_label' in payload:
                raise ValueError('ground truth forbidden')
            if payload.get('preprocessing_version') != self.version:
                raise ValueError('preprocessing_version mismatch')
            x = np.asarray(payload['x'], dtype=np.float32)
            if x.shape != (77,) or not np.isfinite(x).all():
                raise ValueError('invalid feature vector')
            result = queue.Queue(1)
            validation_ms = (time.perf_counter()-validation_start)*1000
            self.jobs.put_nowait((x, result, time.perf_counter()))
            reply, queue_wait_ms, ready = result.get()
            reply.update(validation_ms=validation_ms, queue_wait_ms=queue_wait_ms,
                         worker_handoff_ms=(time.perf_counter()-ready)*1000)
        except queue.Full:
            reply = dict(status='error', error='cloud_queue_full')
        except Exception as exc:
            reply = dict(status='error', error=str(exc))
        return dict(reply, request_id=rid, telemetry=self.telemetry())

class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(None)
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        while True:
            try:
                body = receive(self.request)
                start = time.perf_counter()
                payload = json.loads(body)
                decode_ms = (time.perf_counter()-start)*1000
                reply = self.server.service.handle(payload)
                reply['decode_ms'] = decode_ms
                reply['cloud_residence_ms'] = (time.perf_counter()-start)*1000
                encoded = encode(reply)
                if payload.get('op') not in ('health', 'probe'):
                    encoded = encoded.ljust(1024, b' ')
                encode_end = time.perf_counter()
                send(self.request, encoded)
                logging.debug('request=%s encode_ms=%.6f send_ms=%.6f',
                    payload.get('request_id'),
                    (encode_end-start)*1000-reply['cloud_residence_ms'],
                    (time.perf_counter()-encode_end)*1000)
            except (OSError, EOFError, ValueError):
                return

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128
    def __init__(self, address, service, max_connections=128):
        self.service = service
        self.slots = threading.BoundedSemaphore(max_connections)
        super().__init__(address, Handler)
    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise
    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

def main():
    p = argparse.ArgumentParser()
    p.add_argument('--config', required=True)
    args = p.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text())['cloud_service']
    with threadpool_limits(limits=1):
        detector = CloudFP32Detector(cfg['model'])
        detector.predict_proba_one(np.zeros(77, dtype=np.float32))
        service = CloudService(detector, int(cfg['workers']), int(cfg['queue_size']), cfg['preprocessing_version'])
        with Server((cfg['host'], int(cfg['port'])), service, int(cfg.get('max_connections',128))) as server:
            print('Cloud ready:', server.server_address, flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass

if __name__ == '__main__':
    main()
