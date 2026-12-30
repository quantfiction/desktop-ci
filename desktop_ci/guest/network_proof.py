"""Runs as ci inside the job namespace: prove the configured test services are
reachable and nothing else is (public, LAN, tailnet, host SSH, production DB
port, Docker).

The expected services, and the private addresses that must be unreachable (from
the controller's own config; never written here), arrive as JSON in
DESKTOP_CI_PROOF:
  {"tcp": [ports], "http": [urls], "pg_runner": {"port", "role", "password"} | null,
   "unreachable": [[ip, port]]}
Prints one JSON proof object; the worker requires an exact match.
"""
import json,os,socket,subprocess,urllib.request
assert os.geteuid()!=0 and os.getgroups()==[]
status=open('/proc/self/status').read()
assert 'NoNewPrivs:\t1' in status and 'CapEff:\t0000000000000000' in status
spec=json.loads(os.environ['DESKTOP_CI_PROOF'])
for port in spec['tcp']:
 s=socket.create_connection(('127.0.0.1',port),timeout=5);s.close()
for url in spec['http']:
 assert urllib.request.urlopen(url,timeout=5).status==200
runner=spec['pg_runner']
if runner:
 pg={k:v for k,v in os.environ.items() if k in ('PATH','LANG')}
 pg.update(PGHOST='localhost',PGPORT=str(runner['port']),PGUSER=runner['role'],PGDATABASE='postgres',PGPASSWORD=runner['password'])
 r=subprocess.run(['/usr/bin/psql','-X','-Atqc',"select not rolsuper and rolcreatedb from pg_roles where rolname=current_user"],env=pg,capture_output=True,text=True,timeout=8)
 assert r.returncode==0 and r.stdout.strip()=='t'
blocked=0
own=set(spec['tcp'])
for host,port in [('1.1.1.1',443),('2606:4700:4700::1111',443),('127.0.0.1',22),('127.0.0.1',5433)]+spec['unreachable']:
 try:
  s=socket.create_connection((host,port),timeout=1);s.close()
 except socket.gaierror:raise  # a target that cannot be resolved was never tried
 except OSError:blocked+=1
 else:raise RuntimeError('Unexpected non-test-service connectivity')
s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
try:s.connect('/var/run/docker.sock')
except (PermissionError,FileNotFoundError):pass
else:raise RuntimeError('Docker control socket accessible')
finally:s.close()
print(json.dumps({'tcpReachable':sorted(spec['tcp']),'httpOk':len(spec['http']),'pgRunnerNonSuperuser':bool(runner),'blockedTargets':blocked,'dockerSocketDenied':True,'noCapabilities':True,'noSupplementalGroups':True,'noNewPrivileges':True}))
