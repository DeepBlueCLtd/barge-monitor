const k={owner:"Owner","viewer-emissions":"Viewer with emissions",viewer:"Viewer (weather only)",service:"Service (reads CO₂)","service-no-co2":"Service (no CO₂)"};({...Object.fromEntries(Object.keys(k).map(s=>[s,s])),...Object.fromEntries(Object.entries(k).map(([s,t])=>[t.toLowerCase(),s]))});const p="svc-demo";function j(){const s=[{user:"owner",password:"demo-owner",role:"owner",kind:"user",component:"client"},{user:"friend",password:"demo-friend",role:"viewer",kind:"user",component:"client"},{user:"analyst",password:"demo-analyst",role:"viewer-emissions",kind:"user",component:"client"},{user:"svc-importer",password:p,role:"service",kind:"service",component:"importer"},{user:"svc-data-cleanse",password:p,role:"service",kind:"service",component:"models"},{user:"svc-summaries",password:p,role:"service",kind:"service",component:"models"},{user:"svc-analysis",password:p,role:"service",kind:"service",component:"models"},{user:"svc-new-model-1",password:p,role:"service-no-co2",kind:"service",component:"models"},{user:"svc-new-model-2",password:p,role:"service-no-co2",kind:"service",component:"models"}];return new Map(s.map(t=>[t.user,t]))}const J=["svc-data-cleanse","svc-summaries","svc-analysis","svc-new-model-1","svc-new-model-2"];[...new Set([...j().values()].map(s=>s.password))].sort();function P(s){return j().get(s).password}J.map(s=>s.slice(4));async function R(s,t,e,o){o({stage:"runtime",detail:"loading the Python runtime (Pyodide)",pct:2});const i=await(await import(s+"pyodide.mjs")).loadPyodide({indexURL:s});o({stage:"packages",detail:`loading ${e.join(", ")}`,pct:8}),await i.loadPackage(e,{messageCallback:()=>{}});const n=await fetch(t);if(!n.ok)throw new Error(`could not fetch ${t}: ${n.status}`);return i.unpackArchive(await n.arrayBuffer(),"zip",{extractDir:"/home/pyodide"}),i.runPython(`import sys
for p in ('/home/pyodide', '/home/pyodide/models'):
    p in sys.path or sys.path.insert(0, p)`),i}let r=null,v=null,d="",_="",y=!1,f=!1;const O=[];function S(){w.length&&(l({type:"tap",messages:w}),w=[])}const u=()=>f?new Promise(s=>O.push(s)):Promise.resolve();let w=[],x=0;const l=s=>self.postMessage(s);async function C(s,t,e,o){var g,b;const a=e!=null&&e.toJs?e.toJs({dict_converter:Object.fromEntries}):e,i=o!=null&&o.toJs?o.toJs():o??null;(g=e==null?void 0:e.destroy)==null||g.call(e),(b=o==null?void 0:o.destroy)==null||b.call(o);let n,c;S(),await u();try{n=await fetch(_+t,{method:s,headers:a,body:i,cache:"no-store"}),c=new Uint8Array(await n.arrayBuffer())}catch{return await u(),null}await u();const m={};return n.headers.forEach((E,$)=>m[$.toLowerCase()]=E),[n.status,m,c]}async function N(s,t){var i,n;const e=t!=null&&t.toJs?t.toJs({dict_converter:Object.fromEntries}):t;(i=t==null?void 0:t.destroy)==null||i.call(t);let o;await u();try{o=await fetch(`${_}/mqtt?topic=${encodeURIComponent(s)}`,{method:"GET",headers:e,cache:"no-store"})}catch{return null}await u();const a=(n=o.body)==null?void 0:n.getReader();return{status:o.status,next:async()=>{if(!a)return null;try{const{done:c,value:m}=await a.read();return c?null:m??new Uint8Array}catch{return null}}}}function U(s,t,e,o,a){a||w.push({id:`${d}-${++x}`,t:Date.now()/1e3,src:s,dst:t,letter:"I",summary:e,content:o,model:d,chain:null,hop:0})}async function D(s,t,e,o,a){d=e,_=a,r=await R(s,t,e==="analysis"?["numpy","scikit-learn"]:["numpy"],c=>l({type:"progress",model:e,...c})),r.setStdout({batched:c=>l({type:"stdout",model:e,text:c})}),r.setStderr({batched:c=>l({type:"stderr",model:e,text:c})});const n={"data-cleanse":"data_cleanse",summaries:"summaries",analysis:"analysis"}[e]??`user_${e.replace(/-/g,"_")}`;o!=null&&(await r.loadPackagesFromImports(o),r.FS.writeFile(`/home/pyodide/models/${n}.py`,o)),r.globals.set("_http",C),r.globals.set("_open_stream",N),r.globals.set("_post_tap",U),r.globals.set("_user",`svc-${e}`),r.globals.set("_password",P(`svc-${e}`)),r.runPython(`
import importlib, json, csmodel
from js import Object
from pyodide.ffi import to_js

def _absent(x):  # JavaScript's null arrives as JsNull, not None
    return x is None or type(x).__name__ == "JsNull"

async def _transport(method, path, headers, body):
    r = await _http(method, path, to_js(headers, dict_converter=Object.fromEntries), to_js(body) if body else None)
    if _absent(r):
        raise csmodel.Unavailable("the data server does not answer")
    return int(r[0]), r[1].to_py(), r[2].to_bytes()

async def _stream(topic, headers):
    s = await _open_stream(topic, to_js(headers, dict_converter=Object.fromEntries))
    if _absent(s):
        raise csmodel.Unavailable("the data server does not answer")
    async def chunks():
        while True:
            c = await s.next()
            if _absent(c):
                return
            yield c.to_bytes()
    return int(s.status), chunks()

_mod = importlib.import_module(${JSON.stringify(n)})
model = _mod.MODEL()
api = csmodel.Api(model.id, _transport, _user, _password, stream=_stream)
def _tap(dst, summary, content=None):
    src, to = ("models", "scilibs") if dst == "scilibs" else ("scilibs", "models")
    _post_tap(src, to, f"{model.id}: {summary}", json.dumps(content, default=str)[:4000], False)  # drawn, processing included (D-321)
api.tap = _tap
runner = csmodel.Runner(model, api)

async def tick():
    await runner.step()
    # Whether a run is in hand: a model only waiting for its inputs steps at the idle pace (D-342).
    return [runner.phase, runner.detail, model.label, runner.current is not None]
`),l({type:"progress",model:e,stage:"ready",detail:"model loaded",pct:100}),h()}function A(s){setTimeout(h,s?0:250)}async function h(){if(!r||y)return;if(f)return void setTimeout(h,100);y=!0;let s="live",t=!1;try{const e=await r.globals.get("tick")(),[o,a,i,n]=e.toJs();e.destroy(),s=o,t=o==="processing"&&n===!0,v.postMessage({type:"phase",phase:s,detail:a,label:i}),l({type:"status",model:d,phase:s,detail:a})}catch(e){const o=String((e==null?void 0:e.message)??e).split(`
`).slice(-2).join(" ");v.postMessage({type:"phase",phase:"failed",detail:o,label:d}),l({type:"status",model:d,phase:"failed",detail:o})}finally{y=!1}S(),A(t)}self.onmessage=s=>{const t=s.data;if(t.type==="hold"){if(f=!!t.on,!f)for(const e of O.splice(0))e()}else t.type==="start"&&(v=s.ports[0],D(t.pyodideUrl,t.pyZipUrl,t.model,t.code??null,t.apiUrl).catch(e=>l({type:"progress",model:t.model,stage:"error",detail:String(e),pct:0})))};
//# sourceMappingURL=model.worker-C3I8CD1x.js.map
