import argparse
import json
import uuid
from .transport import CloudClient

def main():
    p = argparse.ArgumentParser()
    p.add_argument('--host', default='10.10.0.2')
    p.add_argument('--port', type=int, default=5050)
    a = p.parse_args()
    c = CloudClient(a.host,a.port)
    health = c.call({'op':'health'})[0]
    print(json.dumps(health, indent=2))
    rid = uuid.uuid4().hex
    r, tx, rx, elapsed, _ = c.call(dict(request_id=rid, preprocessing_version=health['preprocessing_version'], x=[0.0]*77))
    print(json.dumps(r, indent=2))
    assert r['status']=='ok' and r['request_id']==rid
    print(f'Application frame bytes: tx={tx}, rx={rx}')
    print(f'Round trip={elapsed:.6f} ms; RTT estimate={elapsed-r["cloud_residence_ms"]:.6f} ms')
    print('REMOTE INFERENCE: PASS')

if __name__=='__main__':
    main()
