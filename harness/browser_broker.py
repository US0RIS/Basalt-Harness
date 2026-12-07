"""Networkless browser's bounded, host-mediated GET/HEAD protocol.

Browser subprocess has no network and no host credentials. Every requested URL is
independently validated and connected to a pinned address by the existing HTTP transport.
The pipe carries data only, not commands, paths or callable names.
"""
from __future__ import annotations
import base64,json,urllib.parse,time
from .browser_transport import fetch_resource

MAX_TOTAL=32_000_000
MAX_REQUESTS=200
MAX_LINE=12_000_000


def origin(url):
    u=urllib.parse.urlsplit(url)
    if u.scheme not in ('http','https') or not u.hostname or u.username or u.password:raise ValueError('invalid origin')
    return u.scheme,u.hostname.lower(),u.port or (443 if u.scheme=='https' else 80)


class Broker:
    def __init__(self, url, *, allow_hosts=(), allow_ports=None, timeout=20, fetch=fetch_resource):
        self.initial=origin(url);self.local=self.initial[1] in {h.lower() for h in allow_hosts}
        # An allow-listed local/private host is only reachable on explicitly authorized ports (None = legacy: any).
        if self.local and allow_ports is not None and self.initial[2] not in {int(x) for x in allow_ports}:raise ValueError('local port not authorized: set web.allow_local_ports')
        self.deadline=time.monotonic()+timeout;self.total=0;self.requests=0;self.fetch=fetch;self.history=[];self.lifetime_total=0;self.lifetime_requests=0
    def begin_step(self,timeout):
        self.deadline=time.monotonic()+timeout;self.total=0;self.requests=0
    def reply(self,msg):
        try:
            if not isinstance(msg,dict) or set(msg)-{'kind','url','method','headers'} or msg.get('kind')!='fetch':raise ValueError('invalid broker request')
            if self.requests>=MAX_REQUESTS or self.total>=MAX_TOTAL or self.lifetime_requests>=1000 or self.lifetime_total>=128_000_000:raise ValueError('broker quota exhausted')
            self.requests+=1;self.lifetime_requests+=1
            url=msg['url'];method=msg['method'];headers=msg.get('headers',{})
            if not isinstance(url,str) or len(url)>8192 or method not in ('GET','HEAD') or not isinstance(headers,dict):raise ValueError('invalid request fields')
            if len(headers)>20 or any(not isinstance(k,str) or not isinstance(v,str) or len(k)+len(v)>4096 or '\r' in v or '\n' in v for k,v in headers.items()):raise ValueError('invalid request headers')
            target=origin(url);left=self.deadline-time.monotonic()
            if left<=0:raise ValueError('browser deadline')
            allow=[self.initial[1]] if self.local and target==self.initial else []
            status,hdr,data=self.fetch(url,method,headers,allow,timeout=max(.1,min(5,left)),max_bytes=min(8_000_000,MAX_TOTAL-self.total,128_000_000-self.lifetime_total))
            if not isinstance(data,bytes) or len(data)>min(8_000_000,MAX_TOTAL-self.total,128_000_000-self.lifetime_total):raise ValueError('broker response too large')
            self.total+=len(data);self.lifetime_total+=len(data);self.history.append({'url':url,'status':status,'bytes':len(data)})
            return {'ok':True,'status':status,'headers':hdr,'body':base64.b64encode(data).decode('ascii')}
        except Exception as e:
            return {'ok':False,'error':str(e)[:1000]}
