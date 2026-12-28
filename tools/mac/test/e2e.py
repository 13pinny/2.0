"""End-to-end test on a real Mac: three Chrome windows, real clicks. e2e.py <app binary> <drive binary>"""
import http.server, json, os, socketserver, subprocess, sys, tempfile, threading, time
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
class Server(http.server.ThreadingHTTPServer):
    # the stock one looks up the host name, which pops up a local-network permission dialog
    def server_bind(self): socketserver.TCPServer.server_bind(self); self.server_name, self.server_port = 'localhost', 8123
srv = Server(('127.0.0.1', 8123), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
prof = tempfile.mkdtemp()
def chrome(i):
    return subprocess.Popen(['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '--user-data-dir=' + prof,
        '--no-first-run', '--no-default-browser-check', '--disable-backgrounding-occluded-windows',
        '--new-window', f'http://127.0.0.1:8123/?w={i}'], stderr=subprocess.DEVNULL)
def got(k): return {e['w']: e['v'] for e in log if e['k'] == k}
fails = []
def check(what, ok, info=''):
    print('ok  ' if ok else 'FAIL', what, '' if ok else info)
    if not ok:
        fails.append(what); subprocess.run(['screencapture', '-x', f'fail{len(fails)}.png'])
def wait(what, f, s=8, stop=False):
    end = time.time() + s
    while time.time() < end and not f(): time.sleep(.1)
    check(what, f(), [e for e in log if e['k'] != 'geo'][-12:])
    if stop and fails: sys.exit(1)
def drive(*a): subprocess.run([DRIVE, *map(str, a)], check=True)
chrome(1); wait('Chrome opens', lambda: '1' in got('geo'), 60, True)
for i in (2, 3): chrome(i); wait(f'window {i} opens', lambda: str(i) in got('geo'), 20, True)
subprocess.run(['screencapture', '-x', 'start.png'])
app = subprocess.Popen([APP], env={**os.environ, 'MM_LOG': '1'}); time.sleep(3)
assert app.poll() is None, 'app died'
A, G, M, V = 0, 5, 46, 9
drive('key', A); time.sleep(3); drive('key', G)
def tiled():
    g = got('geo'); return len({tuple(v[2:]) for v in g.values()}) == 1 and len({tuple(v[:2]) for v in g.values()}) == 3
wait('tiled at one size', tiled); time.sleep(2.5); check('stays tiled', tiled(), got('geo'))
g = got('geo'); subprocess.run(['screencapture', '-x', 'tiled.png']); print(g); x, y, w, h = g['1']; cx, cy = x + 150, y + 200
drive('click', cx, cy); time.sleep(1.5); print('first click on an inactive window:', got('click'))
log.clear(); drive('click', cx, cy); time.sleep(1.5); check('off = only my window', set(got('click')) == {'1'}, got('click'))
log.clear(); drive('key', M); time.sleep(1); drive('click', cx, cy)
wait('click mirrored to all', lambda: len(got('click')) == 3)
time.sleep(1.5); c = [e for e in log if e['k'] == 'click']
check('once each, same spot', len(c) == 3 and len({tuple(e['v']) for e in c}) == 1, c)
subprocess.run(['screencapture', '-x', 'on.png'])
log.clear(); drive('click', cx, cy); drive('click', cx, cy)
time.sleep(4); c = sorted(e['w'] for e in log if e['k'] == 'click')
check('two quick clicks: twice each', c == list('112233'), c)
log.clear(); drive('scroll', cx, cy, -300)
wait('scroll mirrored', lambda: len(got('scroll')) == 3); time.sleep(1); s = got('scroll')
check('same scroll distance', bool(s) and all(v > 0 for v in s.values()) and max(s.values()) - min(s.values()) <= 5, s); print(s)
log.clear(); drive('click', x + 150, y + 40); wait('fields clicked', lambda: len(got('click')) == 3); time.sleep(1)
subprocess.run('pbcopy', input=b'hello', check=True); drive('key', V)
wait('paste in all', lambda: list(got('input').values()) == ['hello'] * 3); time.sleep(1)
# clicking a tagged window that isn't the active one
log.clear(); x2, y2 = g['2'][:2]; drive('click', x2 + 150, y2 + 200); time.sleep(2.5)
check('click that only brings a window forward: mirrored nowhere', not got('click'), got('click'))
drive('click', x2 + 150, y2 + 200); time.sleep(3)
c = [e['w'] for e in log if e['k'] == 'click']; check('switching window: once each', sorted(c) == ['1', '2', '3'], c)
drive('key', M); time.sleep(1); drive('click', cx, cy); time.sleep(1); log.clear(); drive('click', cx, cy); time.sleep(2)
check('off again', set(got('click')) == {'1'}, got('click'))
check('app still running', app.poll() is None); app.terminate(); subprocess.run(['pkill', '-f', prof])
print('FAILED: ' + ', '.join(fails) if fails else 'ALL PASSED'); sys.exit(bool(fails))
