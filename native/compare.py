"""Run the command and HTTP tests on the native server, or time both servers on private ports."""
import contextlib
import http.client
import json
import os
from pathlib import Path
import random
import select
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
import helpers
import test_server

binary = str(Path(sys.argv[1]).resolve())
original = helpers.ServerCase.command


def command(self, *args):
    return dict(original(self, *args), args=[binary, *args])


def call(port, method, path, data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else None
    start = time.perf_counter_ns()
    with contextlib.closing(http.client.HTTPConnection('127.0.0.1',port,timeout=8)) as conn:
        conn.request(method,path,body,headers or {})
        r = conn.getresponse()
        payload = r.read()
        ns = time.perf_counter_ns() - start
        return ns,(r.status, r.getheader('Content-Type'), r.getheader('x-should-retry'), payload)


class Local:
    def __init__(self, root, native):
        self.home = root / ('native' if native else 'python')
        self.home.mkdir()
        self.native = native
        self.port = helpers.free_port()
        self.models = {'one': helpers.fake('--load', 0.01, '--end', 0.01)}
        config = {'port':self.port, 'models':self.models, 'check_seconds': 0.2}
        (self.home/'tank.json').write_text(json.dumps(config))

    def command(self, *args):
        return (command if self.native else original)(self,*args)

    def start(self):
        self.log = self.home / 'server.log'
        with self.log.open('wb') as log:
            start = time.perf_counter_ns()
            self.server = subprocess.Popen(**self.command('serve'), stdout=log,stderr=log)
        try:
            while time.perf_counter_ns()-start < 8_000_000_000 and self.server.poll() is None:
                try:
                    _,response = call(self.port,'GET','/v1/models')
                    if response[0] == 200 and json.loads(response[-1])['data'][0]['id']=='one':
                        return time.perf_counter_ns()-start
                except ConnectionError:
                    time.sleep(.001)
            raise RuntimeError(self.log.read_text()[-800:])
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self.server.poll() is None:
            self.server.terminate()
        self.server.wait(15)
        if self.server.returncode:
            raise RuntimeError((self.server.returncode, self.log.read_text()[-800:]))

    def cli(self, *args):
        start = time.perf_counter_ns()
        p = subprocess.run(**self.command(*args),timeout=10,capture_output=True)
        ns = time.perf_counter_ns()-start
        return ns, (p.returncode,p.stdout.replace(str(self.port).encode(),b'PORT'),p.stderr)


def compare(scan):
    samples = {}
    counts = []
    def pairs(name, fn, checks=True):
        times = []
        for i in range(8):
            results = {j:fn(j) for j in ((0,1) if i%2 else (1,0))}
            if checks and results[0][1] != results[1][1]:
                raise AssertionError((name,results))
            if i:
                times.append([results[j][0] for j in (0,1)])
                if name=='list': counts.append([results[j][1] for j in (0,1)])
        samples[name] = times
    with subprocess.Popen([scan],stdin=subprocess.PIPE,stdout=subprocess.PIPE) as listing:
        def programs(j):
            if j:
                listing.stdin.write(b'x'); listing.stdin.flush()
                if not select.select([listing.stdout], [], [], 5)[0]: raise TimeoutError('listing programs')
                return tuple(map(int,listing.stdout.readline().split()))
            begin = time.perf_counter_ns()
            items = helpers.system.programs()
            return time.perf_counter_ns()-begin, len(items)
        try: pairs('list',programs,False)
        finally: listing.stdin.close()
    with tempfile.TemporaryDirectory() as folder,contextlib.ExitStack() as stack:
        peers = [Local(Path(folder),native) for native in (False,True)]
        for args in ([], ['ask'], ['add'], ['auto'], ['gaming'], ['agents'], ['serve'], ['status']):
            result = [p.cli(*args,'--help')[1] for p in peers]
            assert result[0] == result[1], (args,result)
        for bad in ([], {'idle_second': 1}, {'idle_seconds':0}, {'check_seconds': True}, {'port':80},
                    {'game_folders':'Games'}, {'models':{'a':{'command':['engine'],'ready':'/'}}},
                    {'models':{'a':{'command':['{port}'],'ready':'without slash'}}}, {'models':{'a':{}}}):
            result = []
            for p in peers:
                path = p.home / 'tank.json'
                original_bytes = path.read_bytes()
                path.write_text(json.dumps(bad))
                result.append(p.cli('status')[1])
                path.write_bytes(original_bytes)
            assert result[0] == result[1] and result[0][0] == 1, (bad,result)
        def start(j):
            peer = peers[j]
            ns = peer.start(); peer.stop()
            return ns,None
        pairs('start',start)
        for p in peers:
            p.start();stack.callback(p.stop)
        for cmd in ['status','gaming','auto']:
            pairs(cmd,lambda j: peers[j].cli(cmd))
        def request(j, body, path='/v1/chat/completions', headers=None):
            return call(peers[j].port,'POST',path,body,headers)
        def answered(j, stream):
            ns, response = request(j, {'model':'one', 'stream':stream})
            assert response[0] == 200 and b'word ' in response[-1], response
            assert (b'[DONE]' in response[-1]) == stream
            return ns, response
        pairs('chat',lambda j: answered(j,False))
        pairs('stream',lambda j: answered(j,True))
        rng = random.Random(42)
        cases = 320
        routes = ['/v1/chat/completions', '/v1/completions', '/v1/responses', '/v1/messages?beta=1',
                  '/v1/messages/count_tokens', '/v1/embeddings', '/v1/other']
        for i in range(cases):
            path = rng.choice(routes)
            prompt = {'role': 'user', 'content': f'Question {i}: "one" or "two"?', 'model': 'ignored'}
            body = rng.choice([[prompt], {'messages': [prompt]},
                               {'model': rng.choice(['one', 'no', False, None, [], {}]), 'messages': [prompt]},
                               {'messages': [prompt], 'model': 'one', 'stream': rng.choice([True, False]),
                                'words': rng.randint(1, 8)}])
            headers = rng.choice([{}, {}, {}, {'Host':'example.test'},{'Origin':'http://example.test'}])
            responses = [request(j,body,path,headers)[1] for j in (0,1)]
            assert responses[0]==responses[1], (path,body,responses)
        for cmd in [['gaming'],['auto'],['agents'],['add',sys.executable,str(ROOT/'tests/fake_engine.py'),'--name','new','--','--context','1024']]:
            values=[p.cli(*cmd)[1] for p in peers]
            assert values[0]==values[1],values
            filename='tank.json' if cmd[0]=='add' else 'mode.txt'
            files=[(p.home/filename).read_bytes().replace(str(p.port).encode(),b'PORT') for p in peers]
            assert files[0]==files[1],files
    print(json.dumps({'load':os.getloadavg(), 'python':sys.version.split()[0], 'cases':cases, 'counts':counts, 'times_ns':samples,
                'median_ms':{key:[statistics.median(series)/1e6 for series in zip(*times)] for key,times in samples.items()}},indent=2))


if __name__ == '__main__':
    if len(sys.argv)>2:
        compare(Path(sys.argv[2]).resolve())
    else:
        with patch.object(helpers.ServerCase,'command',command):
            suite=unittest.defaultTestLoader.loadTestsFromModule(test_server)
            if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful(): raise SystemExit(1)
