"""Independent application-level network and Cloud telemetry probes."""
import threading
import logging

class NetworkMonitor:
    def __init__(self, client, monitor, config):
        from .transport import CloudClient
        self.client = CloudClient(client.host, client.port, float(config.get('probe_timeout_s', 1.0)))
        self.monitor = monitor
        self.interval = float(config.get('probe_interval_ms', 500))/1000
        if self.interval <= 0:
            raise ValueError('probe interval must be positive')
        self.stop_event = threading.Event()
        self.thread = None

    def once(self):
        r, tx, rx, elapsed, _ = self.client.call({'op':'probe'})
        if r.get('status') != 'ok':
            raise RuntimeError('probe failed')
        self.monitor.update_cloud_telemetry(r['telemetry'])
        self.monitor.on_network_transfer(tx, rx, edge_round_trip_ms=elapsed,
            cloud_residence_ms=r['cloud_residence_ms'], source='active', update_goodput=False)

    def loop(self):
        while not self.stop_event.wait(self.interval):
            try:
                self.once()
            except Exception:
                self.monitor.set_cloud_telemetry_status(False)
                self.monitor.set_cloud_service_status(False)
                logging.exception('Cloud probe failed')

    def start(self):
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        self.client.close()
