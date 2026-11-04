"""Loopback-only synthetic UI fixture. No application backend or real data."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / 'mn' / 'static'
BOOTSTRAP = '''<script>
const fixtureItems = Array.from({length:40},(_,index)=>({id:'fixture-'+index,title:'Synthetic task '+index,body:'Synthetic description',done:false,status:'active',workstream_id:'other'}));
let fixtureVersion=0;
window.fetch=async (url, options={})=>{
 let value;
 if(url==='/api/todos') { if(options.method==='PUT')fixtureVersion++; value={items:fixtureItems,suggested:[],version:fixtureVersion,slack_poll:{}}; }
 else if(url==='/api/workstreams') value=[{id:'other',name:'Other',parent_id:null}];
 else if(url==='/api/state') value={upcoming:[],hidden_upcoming:[],meetings:[],recording:false};
 else if(url==='/api/signin/status') value={snowflake:{status:'signed_in'}};
 else if(url==='/api/calendar/insights') value={status:'ready',freshness:{fetched_at:Date.now()/1000},conflicts:[],notices:[]};
 else throw new Error('Fixture denies endpoint: '+url);
 return {ok:true,status:200,json:async()=>structuredClone(value)};
};
</script>'''


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/':
            data = (STATIC / 'index.html').read_text().replace('<script src="/static/editor.js">', BOOTSTRAP + '<script src="/static/editor.js">').encode()
            mime = 'text/html'
        elif self.path.startswith('/static/') and '/' not in self.path[len('/static/'):]:
            file = STATIC / self.path[len('/static/'):]
            if not file.is_file():
                self.send_error(404)
                return
            data = file.read_bytes()
            mime = 'text/css' if file.suffix == '.css' else 'application/javascript' if file.suffix == '.js' else 'image/svg+xml'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self'; connect-src 'none'; frame-src 'none'")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    HTTPServer(('127.0.0.1', 8799), Handler).serve_forever()
