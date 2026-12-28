"""End-to-end test on a real Mac: three Chrome windows, real clicks. e2e.py <app binary> <drive binary>"""
import http.server, json, os, subprocess, sys, tempfile, threading, time
APP, DRIVE = sys.argv[1:3]
log = []
PAGE = b"""<!doctype html><title>w</title><body style="margin:0;height:5000px">
<input id=i style="position:fixed;top:0;left:0;width:100vw;height:80px;font-size:30px">
<script>
const w=new URLSearchParams(location.search).get('w');document.title='win'+w;
const s=(k,v)=>fetch('/log',{method:'POST',body:JSON.stringify({w,k,v})});
addEventListener('click',e=>s('click',[e.clientX,e.clientY]));
let t;addEventListener('scroll',()=>{clearTimeout(t);t=setTimeout(()=>s('scroll',scrollY),200)});
i.addEventListener('input',()=>s('input',i.value));
setInterval(()=>s('geo',[screenX,screenY+outerHeight-innerHeight,innerWidth,innerHeight]),500);
</script>"""
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(PAGE)
    def do_POST(self):
        log.append(json.loads(self.rfile.read(int(self.headers['Content-Length'])))); self.send_response(204); self.end_headers()
    def log_message(self, *a): pass
srv = http.server.ThreadingHTTPServer(('127.0.0.1', 8123), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
prof = tempfile.mkdtemp()
def chrome(i):
    return subprocess.Popen(['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '--user-data-dir=' + prof,
        '--no-first-run', '--no-default-browser-check', '--disable-backgrounding-occluded-windows',
        '--new-window', f'http://127.0.0.1:8123/?w={i}'], stderr=subprocess.DEVNULL)
def got(k): return {e['w']: e['v'] for e in log if e['k'] == k}
def wait(what, f, s=25):
    end = time.time() + s
    while time.time() < end:
        if f(): print('ok  ', what); return
        time.sleep(.2)
    subprocess.run(['screencapture', '-x', 'fail.png'])
    print('FAIL', what, [e for e in log if e['k'] != 'geo'][-12:], got('geo')); sys.exit(1)
def drive(*a): subprocess.run([DRIVE, *map(str, a)], check=True)
chrome(1); time.sleep(8)
for i in (2, 3): chrome(i); time.sleep(2)
wait('3 windows open', lambda: len(got('geo')) == 3, 60)
app = subprocess.Popen([APP], env={**os.environ, 'MM_LOG': '1'}); time.sleep(3)
assert app.poll() is None, 'app died'
A, G, M, V, C = 0, 5, 46, 9, 8
drive('key', A); time.sleep(1); drive('key', G); time.sleep(3)
g = got('geo'); print(g)
sizes = {tuple(v[2:]) for v in g.values()}
assert len(sizes) == 1 and len({tuple(v[:2]) for v in g.values()}) == 3, 'not tiled'
print('ok   tiled at one size')
x, y, w, h = g['1']; cx, cy = x + 60, y + 200
drive('click', cx, cy); time.sleep(1.5); print('first click on an inactive window:', got('click'))
subprocess.run(['screencapture', '-x', 'first.png'])
drive('click', cx, cy); wait('off = only my window', lambda: set(got('click')) == {'1'}, 5)
log.clear(); drive('key', M); time.sleep(1); drive('click', cx, cy)
wait('click mirrored to all', lambda: len(got('click')) == 3)
time.sleep(2); c = [e for e in log if e['k'] == 'click']
assert len(c) == 3 and len({tuple(e['v']) for e in c}) == 1, c; print('ok   once each, same spot', c[0]['v'])
subprocess.run(['screencapture', '-x', 'on.png'])
log.clear(); drive('click', cx, cy); drive('click', cx, cy)
wait('two quick clicks queued', lambda: sum(e['k'] == 'click' for e in log) == 6)
log.clear(); drive('scroll', cx, cy, -300)
wait('scroll mirrored', lambda: len(got('scroll')) == 3); time.sleep(1); s = got('scroll'); print('     ', s)
assert all(v > 0 for v in s.values()) and max(s.values()) - min(s.values()) <= 5, s
log.clear(); drive('click', x + 60, y + 40); wait('fields clicked', lambda: len(got('click')) == 3); time.sleep(1)
subprocess.run('pbcopy', input=b'hello', check=True); drive('key', V)
wait('paste in all', lambda: list(got('input').values()) == ['hello'] * 3)
time.sleep(1); drive('key', M); time.sleep(1); log.clear(); drive('click', cx, cy); time.sleep(2)
assert set(got('click')) == {'1'}, got('click'); print('ok   off again')
assert app.poll() is None; app.terminate(); print('ALL PASSED')
subprocess.run(['pkill', '-f', prof])
