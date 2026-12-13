import threading
import unittest
from .cloud_server import CloudService, Server
from .transport import CloudClient

class FakeDetector:
    def predict_proba_one(self, x):
        return .75

class TransportTest(unittest.TestCase):
    def test_round_trip(self):
        service = CloudService(FakeDetector(), 2, 4, 'test')
        with Server(('127.0.0.1', 0), service) as server:
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                c = CloudClient(*server.server_address)
                self.assertEqual(c.call({'op':'health'})[0]['workers'],2)
                req = dict(request_id='r1', preprocessing_version='test', x=[0]*77)
                r, sent, received, elapsed, _ = c.call(req)
                self.assertEqual(r['prediction'],1)
                self.assertEqual(r['request_id'],'r1')
                self.assertGreater(sent+received,0)
                self.assertGreaterEqual(elapsed,r['cloud_residence_ms'])
                self.assertEqual(c.call(dict(req, true_label=1))[0]['status'],'error')
                self.assertEqual(c.call(dict(req, x=[0]))[0]['status'],'error')
                self.assertEqual(c.call(dict(req, preprocessing_version='bad'))[0]['status'],'error')
                sock = c.local.sock
                self.assertEqual(c.call(req)[0]['status'], 'ok')
                self.assertIs(c.local.sock, sock)
                c.close_current()
                self.assertEqual(c.call(req)[0]['status'], 'ok')
                self.assertIsNot(c.local.sock, sock)
                c.close()
            finally:
                server.shutdown()
                t.join()

if __name__ == '__main__':
    unittest.main()
