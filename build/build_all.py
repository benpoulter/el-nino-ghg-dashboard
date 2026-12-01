#!/usr/bin/env python3
"""Data pipeline for the El Niño GHG Dashboard.

Usage: python3 build_all.py <step>      (run_all.sh runs the weekly steps in order)
Downloads and intermediate files go to ./data (cached between GitHub Actions runs).
`assemble` replaces the data and image blocks inside ../dashboard-single.html in place,
`test` checks the page in headless Chromium, and `split` writes the GitHub Pages copy
(../index.html + ../data/). Long-running steps are resumable and budget-aware.
Helper scripts called from here: ndvi_hi.py, bg_fetch.py, geoscf_fetch2.py, s3ndvi.py, cards.py.
"""
import os, sys, re, io, csv, json, glob, gzip, base64, html, calendar, subprocess, math, datetime as dt
import numpy as np
D='data'; os.makedirs(D,exist_ok=True)
def _months(n=13):
    t=dt.date.today(); out=[]
    for k in range(n-1,-1,-1):
        y,m=t.year,t.month-k
        while m<1: m+=12; y-=1
        out.append((y,m))
    return out
MONTHS=_months()                       # last 13 calendar months ending in the current (partial) month
os.environ['MONTHS_JSON']=json.dumps(MONTHS)
SNAPSHOT=dt.date.today().strftime('%-d %b %Y')
def sh(cmd): subprocess.run(cmd,shell=True,check=True)
def http_get(url,tries=5,**kw):
    """requests.get with retries and backoff on 5xx, 429 and network errors (data providers have transient outages)."""
    import requests, time
    kw.setdefault('timeout',120); last=None
    for k in range(tries):
        try:
            r=requests.get(url,**kw)
            if r.status_code<500 and r.status_code!=429: return r
            last=f'HTTP {r.status_code}'
        except requests.RequestException as e: last=str(e)[:120]
        wait=min(120,5*2**k); print(f'  retry {k+1}/{tries} in {wait}s: {url.split("?")[0]} ({last})',flush=True); time.sleep(wait)
    raise RuntimeError(f'{url.split("?")[0]} failed after {tries} attempts: {last}')
import time
_T0=float(os.environ.get('BUILD_START',time.time())); _BUDGET=float(os.environ.get('BUILD_BUDGET_MIN','150'))*60
def over_budget(reserve_min=25):
    """True when less than reserve_min minutes of the run budget remain (leaves time for assemble/test/split)."""
    return time.time()-_T0 > _BUDGET-reserve_min*60
def metrics(pts):
    pts=sorted(pts); y,m,v=pts[-1]
    base=[p[2] for p in pts if p[1]==m and y-5<=p[0]<=y-1]; prev=[p[2] for p in pts if p[0]==y-1 and p[1]==m]
    return dict(latest=[y,m,v],anom=round(v-sum(base)/len(base),2) if len(base)>=3 else None,yoy=round(v-prev[0],2) if prev else None,nbase=len(base),series=[list(p) for p in pts])

def nrt_monthly(f,after,min_hours=100):
    """Monthly means from NOAA's near-real-time hourly in-situ file, using only hours flagged as valid and selected
    as background ('..' in the first two flag columns), for months after `after`; months with < min_hours are left out.
    Checked against GML's own preliminary Mauna Loa monthly means: agreement within +/-0.2 ppm."""
    if not os.path.exists(f) or os.path.getsize(f)<5000: return []
    acc={}; fields=None
    for line in open(f):
        if line.startswith('#'): continue
        p=line.split()
        if fields is None: fields=p; continue
        d=dict(zip(fields,p))
        try: y,m,v=int(d['year']),int(d['month']),float(d['value'])
        except Exception: continue
        if v<=0 or not d.get('qcflag','').startswith('..') or (y,m)<=after: continue
        acc.setdefault((y,m),[]).append(v)
    return [(y,m,round(sum(v)/len(v),2)) for (y,m),v in sorted(acc.items()) if len(v)>=min_hours]

# ---------------- NOAA GGRN flasks (CO2, CH4) + Mauna Loa preliminary ----------------
def step_noaa():
    for gas in ('co2','ch4'):
        os.makedirs(f'{D}/noaa_{gas}',exist_ok=True)
        base=f'https://gml.noaa.gov/aftp/data/trace_gases/{gas}/flask/surface/txt/'
        lst=subprocess.run(f'curl -s {base}',shell=True,capture_output=True,text=True).stdout
        for f in sorted(set(re.findall(rf'{gas}_[a-z0-9]+_surface-flask_1_ccgg_month\.txt',lst))):
            sh(f'curl -s -o {D}/noaa_{gas}/{f} {base}{f}')
    sh(f'curl -s "https://gml.noaa.gov/dv/site/?program=ccgg" -o {D}/noaa_sites.html')
    sh(f'curl -s -o {D}/co2_mm_mlo.csv https://gml.noaa.gov/webdata/ccgg/trends/co2/co2_mm_mlo.csv')
    os.makedirs(f'{D}/noaa_obs',exist_ok=True)
    for gas in ('co2','ch4'):
        for st in ('brw','mlo','mko','smo','spo'): sh(f'curl -s -o {D}/noaa_obs/{gas}_{st}.txt https://gml.noaa.gov/aftp/data/trace_gases/{gas}/in-situ/surface/txt/{gas}_{st}_surface-insitu_1_ccgg_MonthlyData.txt')
    for gas in ('co2','ch4'):   # near-real-time hourly CO2 and CH4 (preliminary; released monthly)
        for st in ('BRW','MLO','MKO','SMO','SPO'):
            sh(f'curl -s -o {D}/noaa_obs/nrt_{gas}_{st}.txt https://gml.noaa.gov/aftp/data/trace_gases/{gas}/in-situ/surface/nrt/{gas}_{st}_surface-insitu_1_ccgg_HourlyData_nrt.txt')

# ---------------- ICOS (CO2, CH4) via SPARQL + anonymous /cpb ----------------
Q_ST='''prefix cpmeta: <http://meta.icos-cp.eu/ontologies/cpmeta/>
select ?id ?name ?lat ?lon ?elev ?country where { ?st a cpmeta:AS . ?st cpmeta:hasStationId ?id ; cpmeta:hasName ?name ; cpmeta:hasLatitude ?lat ; cpmeta:hasLongitude ?lon .
 optional{?st cpmeta:hasElevation ?elev} optional{?st cpmeta:countryCode ?country} }'''
def Q_OBJ(gas):
    G=gas.capitalize()
    return f'''prefix cpmeta: <http://meta.icos-cp.eu/ontologies/cpmeta/>
prefix prov: <http://www.w3.org/ns/prov#>
select ?dobj ?specLabel ?stId ?samplingHeight ?timeStart ?timeEnd where {{
 values ?spec {{<http://meta.icos-cp.eu/resources/cpmeta/atc{G}NrtGrowingDataObject> <http://meta.icos-cp.eu/resources/cpmeta/atc{G}L2DataObject>}}
 ?dobj cpmeta:hasObjectSpec ?spec . ?spec rdfs:label ?specLabel .
 ?dobj cpmeta:wasAcquiredBy ?acq . ?acq prov:wasAssociatedWith ?st . ?st cpmeta:hasStationId ?stId .
 optional {{?acq cpmeta:hasSamplingHeight ?samplingHeight}}
 ?dobj cpmeta:hasStartTime|(cpmeta:wasAcquiredBy/prov:startedAtTime) ?timeStart .
 ?dobj cpmeta:hasEndTime|(cpmeta:wasAcquiredBy/prov:endedAtTime) ?timeEnd .
 filter not exists {{[] cpmeta:isNextVersionOf ?dobj}} }}'''
def sparql(q):
    import requests
    r=requests.post('https://meta.icos-cp.eu/sparql',data={'query':q},headers={'Accept':'text/csv'}); r.raise_for_status()
    return list(csv.DictReader(io.StringIO(r.text)))
def step_icos():
    import urllib.request, collections
    from icoscp_core.icos import meta
    from icoscp_core.cpb import TableRequest, codec_from_dobj_meta
    smeta={r['id']:r for r in sparql(Q_ST)}
    H={"Accept":"application/octet-stream","Content-Type":"application/json","User-Agent":"Mozilla/5.0","Referer":"https://data.icos-cp.eu/portal/","Origin":"https://data.icos-cp.eu"}
    out={}
    for gas in ('co2','ch4'):
        rows=sparql(Q_OBJ(gas)); by=collections.defaultdict(list)
        for r in rows: by[r['stId']].append(r)
        for sid,objs in by.items():
            if sid not in smeta: continue
            h=max(float(o['samplingHeight'] or 0) for o in objs); sel=[o for o in objs if float(o['samplingHeight'] or 0)==h]
            monthly={}
            for o in sorted(sel,key=lambda o:('NRT' in o['specLabel'],o['timeStart'])):
                try:
                    dobj=meta.get_dobj_meta(o['dobj']); codec=codec_from_dobj_meta(dobj,TableRequest(['TIMESTAMP',gas],None,None))
                    req=urllib.request.Request("https://data.icos-cp.eu/cpb",data=json.dumps(codec.json_payload).encode(),headers=H,method="POST")
                    arr=codec.parse_cpb_response(io.BytesIO(urllib.request.urlopen(req,timeout=90).read()),False)
                except Exception as e: print('fail',sid,gas,e); continue
                isL2='Release' in o['specLabel']; ts=arr['TIMESTAMP'].astype('datetime64[M]'); v=arr[gas].astype(float); ok=~np.isnan(v)
                for mo in np.unique(ts[ok]):
                    vv=v[ok&(ts==mo)]; key=str(mo)
                    if key in monthly and monthly[key][2] and not isL2: continue
                    if key in monthly and monthly[key][2]==isL2: s,n,_=monthly[key]; monthly[key]=(s+vv.sum(),n+len(vv),isL2)
                    else: monthly[key]=(vv.sum(),len(vv),isL2)
            ser=sorted((k,round(s/n,2)) for k,(s,n,_) in monthly.items() if n>=120)
            if not ser: continue
            sm=smeta[sid]; st=out.setdefault(sid,dict(id=sid,net='ICOS',name=sm['name'],country=sm['country'],lat=float(sm['lat']),lon=float(sm['lon']),elev=float(sm['elev']) if sm['elev'] else None,height=h,vars={}))
            st['vars'][gas]=metrics([(int(k[:4]),int(k[5:7]),v) for k,v in ser]); print(sid,gas,ser[-1],flush=True)
    # platform / measurement tags; stations with an ICOS flask programme
    try:
        fl=sparql('''prefix cpmeta: <http://meta.icos-cp.eu/ontologies/cpmeta/>
prefix prov: <http://www.w3.org/ns/prov#>
select distinct ?stId where { ?dobj cpmeta:hasObjectSpec ?spec . ?spec rdfs:label ?label . ?dobj cpmeta:wasAcquiredBy/prov:wasAssociatedWith ?st . ?st cpmeta:hasStationId ?stId . filter(regex(?label,"Flask Release")) }''')
        flask={r['stId'] for r in fl}
    except Exception: flask=set()
    for st in out.values():
        h=st.get('height') or 0; e=st.get('elev') or 0
        st['platform']='Tall tower' if h>=50 else 'Mountain station' if e>=1500 else 'Surface / coastal station'
        st['measurement']='In-situ continuous analyser (CRDS/FTIR), ICOS ATC Level 2 + NRT'; st['flasks']=st['id'] in flask
    json.dump(out,open(f'{D}/icos.json','w'))

# ---------------- OpenAQ ----------------
def step_openaq():
    import time, math
    K=os.environ['OPENAQ_API_KEY']; H={'X-API-Key':K}
    allr=[]
    for page in range(1,30):
        r=http_get('https://api.openaq.org/v3/locations',params=dict(parameters_id=2,monitor='true',limit=1000,page=page),headers=H); r.raise_for_status()
        res=r.json()['results']; allr+=res
        if len(res)<1000: break
        time.sleep(1.2)
    cutoff=(dt.datetime.utcnow()-dt.timedelta(days=30)).strftime('%Y-%m-%d')
    rec=[x for x in allr if x.get('datetimeLast') and x['datetimeLast']['utc']>=cutoff and x.get('coordinates')]
    cells={}
    for x in rec:
        k=(math.floor(x['coordinates']['latitude']/0.75),math.floor(x['coordinates']['longitude']/0.75)); first=(x.get('datetimeFirst') or {}).get('utc','9999')
        if k not in cells or first<cells[k][0]: cells[k]=(first,x)
    sel=[v[1] for v in cells.values()]
    sp=f'{D}/openaq_series.json'; ser=json.load(open(sp)) if os.path.exists(sp) else {}
    sm=f'{D}/openaq_fetched.json'; fetched=json.load(open(sm)) if os.path.exists(sm) else {}
    today=dt.date.today().isoformat(); stale=(dt.date.today()-dt.timedelta(days=6)).isoformat()
    # new sites first, then the sites whose series were fetched longest ago
    order=sorted(sel,key=lambda x:(str(x['id']) in ser, fetched.get(str(x['id']),'0000')))
    done=0
    for i,x in enumerate(order):
        lid=str(x['id'])
        if lid in ser and fetched.get(lid,'0000')>=stale: continue
        if over_budget(60): print('OpenAQ: budget reached, remaining sites deferred to the next run'); break
        sid=[q['id'] for q in x['sensors'] if q['parameter']['id']==2][0]
        old=dict(ser.get(lid,[])); frm='2019-01-01'
        if old: y,m=map(int,max(old)[:7].split('-')); m-=2
        if old:
            while m<1: m+=12; y-=1
            frm=f'{y}-{m:02d}-01'
        try: r=http_get(f'https://api.openaq.org/v3/sensors/{sid}/days/monthly',params=dict(limit=100,date_from=frm),headers=H)
        except RuntimeError as e: print('OpenAQ sensor',sid,e); continue
        if r.status_code==200:
            for mm in r.json().get('results',[]): old[mm['period']['datetimeFrom']['local'][:7]]=mm['value']
            ser[lid]=sorted(old.items()); fetched[lid]=today
        elif lid not in ser: ser[lid]=[]
        done+=1; time.sleep(1.05)
        if done%50==0: json.dump(ser,open(sp,'w')); json.dump(fetched,open(sm,'w')); print(done,'fetched',flush=True)
    json.dump(ser,open(sp,'w')); json.dump(fetched,open(sm,'w')); print('OpenAQ series fetched this run:',done)
    out=[]
    for x in sel:
        s=ser.get(str(x['id']))
        if not s: continue
        pts=sorted((int(k[:4]),int(k[5:7]),round(v,1)) for k,v in s if v is not None and 0<=v<1000)
        if not pts or pts[-1][0]<MONTHS[-1][0]: continue
        st=dict(id=str(x['id']),net='OpenAQ',name=(x['name'] or f"OpenAQ {x['id']}")[:60],country=x['country']['name'],provider=(x.get('provider') or {}).get('name'),lat=round(x['coordinates']['latitude'],4),lon=round(x['coordinates']['longitude'],4),vars={'pm25':metrics(pts)})
        out.append(st)
    json.dump(out,open(f'{D}/aq.json','w'))

def step_stations():
    s=open(f'{D}/noaa_sites.html').read(); meta={}
    for r in re.findall(r'<tr[^>]*>(.*?)</tr>',s,re.S):
        c=[html.unescape(re.sub('<[^>]+>','',x)).strip() for x in re.findall(r'<td[^>]*>(.*?)</td>',r,re.S)]
        if len(c)>=6:
            try: meta[c[0].rstrip('*')]=dict(name=c[1],country=c[2],lat=float(c[3]),lon=float(c[4]),elev=float(c[5]) if c[5] else None)
            except: pass
    noaa={}
    for gas in ('co2','ch4'):
        for f in glob.glob(f'{D}/noaa_{gas}/{gas}_*_month.txt'):
            code=os.path.basename(f).split('_')[1].upper(); pts=[]
            for line in open(f):
                if line.startswith('#'): continue
                p=line.split()
                if len(p)==4: pts.append((int(p[1]),int(p[2]),float(p[3])))
            pts=[p for p in pts if p[0]>=2015]
            if not pts or pts[-1][0]<MONTHS[-1][0]-2 or code not in meta: continue
            noaa.setdefault(code,dict(id=code,net='NOAA',**meta[code],vars={}))['vars'][gas]=metrics(pts)
    # Mauna Loa preliminary extension
    if 'MLO' in noaa and 'co2' in noaa['MLO']['vars']:
        d=noaa['MLO']['vars']['co2']; last=tuple(d['series'][-1][:2]); add=[]
        for line in open(f'{D}/co2_mm_mlo.csv'):
            p=line.strip().split(',')
            if p[0].isdigit() and (int(p[0]),int(p[1]))>last: add.append([int(p[0]),int(p[1]),float(p[3])])
        if add:
            d.update(metrics([tuple(x) for x in d['series']+add])); d['prelimFrom']=f"{add[0][0]}-{add[0][1]:02d}"
    # NOAA baseline observatories (continuous in-situ)
    obs={}
    for gas in ('co2','ch4'):
        for st in ('brw','mlo','mko','smo','spo'):
            f=f'{D}/noaa_obs/{gas}_{st}.txt'; hdr={}; fields=None; pts=[]
            if os.path.exists(f) and os.path.getsize(f)>=5000:
                for line in open(f):
                    if line.startswith('#'):
                        mm=re.match(r'# (site_name|site_latitude|site_longitude|site_elevation) : (.*)',line.strip())
                        if mm: hdr[mm.group(1)]=mm.group(2)
                        continue
                    p=line.split()
                    if fields is None: fields=p; continue
                    d=dict(zip(fields,p))
                    try: y,mo,v=int(d['year']),int(d['month']),float(d['value'])
                    except Exception: continue
                    if not d.get('qcflag','...').startswith('.') or v<=-999: continue
                    if (gas=='co2' and 300<v<600 or gas=='ch4' and 1500<v<2500) and y>=2015: pts.append((y,mo,round(v,2)))
            # preliminary months from NOAA's near-real-time hourly files (CO2 and CH4) after the official release
            add=nrt_monthly(f'{D}/noaa_obs/nrt_{gas}_{st.upper()}.txt',tuple(pts[-1][:2]) if pts else (0,0))
            if len(pts)+len(add)<(10 if add else 24): continue
            so=obs.get(st.upper())
            if so is None:
                if not hdr: continue
                nm=hdr.get('site_name','').replace(' Atmospheric Baseline Observatory','').replace('Observatory','').strip(); nm={'Barrow':'Utqiaġvik (Barrow)','Tutuila':'American Samoa (Tutuila)'}.get(nm,nm)
                so=obs.setdefault(st.upper(),dict(id=st.upper(),net='NOAAobs',name=nm,country='United States' if st in ('brw','mlo','mko') else 'American Samoa' if st=='smo' else 'Antarctica',lat=float(hdr['site_latitude']),lon=float(hdr['site_longitude']),elev=float(hdr['site_elevation']),measurement='Continuous in-situ analyser (NOAA GML baseline observatory)',vars={}))
            so['vars'][gas]=metrics(pts+add)
            if add: so['vars'][gas]['prelimFrom']=f"{add[0][0]}-{add[0][1]:02d}"; so['vars'][gas]['prelimSrc']='nrt'
    if 'MLO' in obs and 'co2' in obs['MLO']['vars'] and not obs['MLO']['vars']['co2'].get('prelimFrom') and os.path.exists(f'{D}/co2_mm_mlo.csv'):
        d=obs['MLO']['vars']['co2']; last=tuple(d['series'][-1][:2]); add=[]
        for line in open(f'{D}/co2_mm_mlo.csv'):
            p=line.strip().split(',')
            if p[0].isdigit() and (int(p[0]),int(p[1]))>last: add.append((int(p[0]),int(p[1]),float(p[3])))
        if add: d.update(metrics([tuple(x) for x in d['series']]+add)); d['prelimFrom']=f"{add[0][0]}-{add[0][1]:02d}"
    # networks not rebuilt in this run (e.g. the monthly NOAA-only check without a cache) keep the page's current data
    def _page_net(k):
        mm=re.search(r'<script id="d-st" type="application/json" data-gz="1">(.*?)</script>',open(PAGE).read(),re.S)
        return json.loads(gzip.decompress(base64.b64decode(mm.group(1)))).get(k,[])
    icos=json.load(open(f'{D}/icos.json')) if os.path.exists(f'{D}/icos.json') else {x['id']:x for x in _page_net('icos')}
    aq=json.load(open(f'{D}/aq.json')) if os.path.exists(f'{D}/aq.json') else _page_net('aq')
    socat=json.load(open(f'{D}/socat.json')) if os.path.exists(f'{D}/socat.json') else None
    if socat is None:
        try:
            mm=re.search(r'<script id="d-st" type="application/json" data-gz="1">(.*?)</script>',open(PAGE).read(),re.S); socat=json.loads(gzip.decompress(base64.b64decode(mm.group(1)))).get('socat',[])
        except Exception: socat=[]
    pmel=[]
    try:
        mm=re.search(r'<script id="d-st" type="application/json" data-gz="1">(.*?)</script>',open(PAGE).read(),re.S); pmel=json.loads(gzip.decompress(base64.b64decode(mm.group(1)))).get('pmel',[])
    except Exception: pass
    json.dump(dict(icos=list(icos.values()),noaa=list(noaa.values()),noaaobs=list(obs.values()),aq=aq,socat=socat,pmel=pmel),open(f'{D}/stations.json','w'))

# ---------------- OCO-2 Fwd_FP / Lite 16-day windows ----------------
def step_oco2():
    import netCDF4 as nc
    TOK=os.environ.get('EARTHDATA_TOKEN','').strip()
    if len(TOK)<200: raise SystemExit('EARTHDATA_TOKEN missing or truncated (%d chars); set the repository secret'%len(TOK))
    B='https://oco2.gesdisc.eosdis.nasa.gov/data/OCO2_DATA/'
    def listing(prod,year):
        out=subprocess.run(f'curl -s {B}{prod}/{year}/',shell=True,capture_output=True,text=True).stdout
        return {m[11:17]:m for m in set(re.findall(r'oco2_(?:Fw|Lt)CO2_\d{6}_B[0-9A-Za-z]+_[0-9s]+\.nc4',out))}
    yrs=sorted(set(y for y,m in MONTHS)|{MONTHS[0][0]-1}); files={}
    for prod in ('OCO2_L2_Fwd_FP.11.3','OCO2_L2_Fwd_FP.11.2','OCO2_L2_Lite_FP.11.3r'):
        for y in yrs:
            for k,f in listing(prod,y).items(): files.setdefault(k,(prod,f))
    ends=[dt.date(y,m,15) for y,m in MONTHS]; NY,NX=720,1440; out=[]
    os.makedirs(f'{D}/oco2dl',exist_ok=True)
    os.makedirs(f'{D}/oco2grid',exist_ok=True)
    for e in ends:
        cp=f'{D}/oco2grid/{e}.json'
        if os.path.exists(cp) and e<dt.date.today()-dt.timedelta(days=3): out.append(json.load(open(cp))); print(e,'cached'); continue
        if over_budget(): print('OCO-2: budget reached, remaining windows deferred to the next run'); break
        S=np.zeros((NY,NX)); N=np.zeros((NY,NX)); n=0; ok=0; srcs=set()
        todo=[]
        for i in range(16):
            d=e-dt.timedelta(days=i); k=d.strftime('%y%m%d')
            if k in files: todo.append((d,)+files[k])
        from concurrent.futures import ThreadPoolExecutor
        def _dl(item):
            d,prod,fn=item; path=f'{D}/oco2dl/{fn}'
            for attempt in range(4):
                subprocess.run(f'curl -s -L -m 600 --retry 2 -H "Authorization: Bearer {TOK}" -o {path} {B}{prod}/{d.year}/{fn}',shell=True)
                if os.path.exists(path) and open(path,'rb').read(8).startswith(b'\x89HDF'): break
                time.sleep(5*(attempt+1))
            return item,path
        with ThreadPoolExecutor(4) as ex: dls=list(ex.map(_dl,todo))
        for (d,prod,fn),path in dls:
            if not os.path.exists(path): continue
            head=open(path,'rb').read(8)
            if not head.startswith(b'\x89HDF'):
                msg=open(path,'rb').read(300).decode('utf-8','ignore')
                if '401' in msg or 'Unauthorized' in msg or 'urs.earthdata' in msg: raise SystemExit('GES DISC rejected the Earthdata token (401). Regenerate it at urs.earthdata.nasa.gov and update the EARTHDATA_TOKEN secret.')
                os.remove(path); print('not a NetCDF file, skipped',fn); continue
            try:
                ds=nc.Dataset(path); x=np.array(ds.variables['xco2'][:],float); q=np.array(ds.variables['xco2_quality_flag'][:]); la=np.array(ds.variables['latitude'][:]); lo=np.array(ds.variables['longitude'][:]); ds.close()
            except Exception: os.remove(path); continue
            g=(q==0)&np.isfinite(x)&(x>350)&(x<500); x,la,lo=x[g],la[g],lo[g]
            iy=np.clip(((90-la)*4).astype(int),0,NY-1); ix=np.clip(((lo+180)*4).astype(int),0,NX-1)
            np.add.at(S,(iy,ix),x); np.add.at(N,(iy,ix),1); n+=len(x); ok+=1; srcs.add(prod); os.remove(path)
        if ok==0: continue
        g=np.where(N>0,S/np.maximum(N,1),np.nan)
        rec=dict(end=str(e),start=str(e-dt.timedelta(days=15)),days=ok,n=n,cells=int((N>0).sum()),mean=float(np.nanmean(g)),src=sorted(srcs),b64=base64.b64encode(np.where(np.isnan(g),-32768,np.round(g*10)).astype(np.int16).tobytes()).decode())
        if ok>=max(10,len(todo)-2): json.dump(rec,open(cp,'w'))
        else: print('OCO-2 window',e,'incomplete (',ok,'of',len(todo),'days) - not cached, will retry next run')
        out.append(rec); print(e,ok,n,flush=True)
    print('windows built',len(out),'of',len(ends),'; daily files found',len(files))
    if not out: raise SystemExit('OCO-2: no windows built')
    json.dump(dict(res=0.25,ny=NY,nx=NX,cycles=out),open(f'{D}/oco2_fwd.json','w'))

# ---------------- remaining steps delegate to the reference scripts ----------------
def step_modis():  sh('python3 ndvi_hi.py')          # writes ndvi_hi/anom_*.png + meta.json
def step_geoscf(): sh('python3 geoscf_fetch2.py')    # PM2.5 monthly npy, then pm.json via assemble helper
def step_gibs():   sh('python3 bg_fetch.py')         # AIRS CO + monthly VIIRS fire grids
def step_s3ndvi():
    print('Sentinel-3 NDVI: see README step 7; the interactive code is reproduced in s3ndvi.py'); sh('python3 s3ndvi.py')
def step_enso():
    os.makedirs(f'{D}/enso',exist_ok=True)
    for u,f in [('https://www.cpc.ncep.noaa.gov/data/indices/wksst9120.for','wksst.txt'),('https://www.cpc.ncep.noaa.gov/data/indices/oni.ascii.txt','oni.txt'),('https://gml.noaa.gov/webdata/ccgg/trends/co2/co2_mm_gl.csv','co2_mm_gl.csv'),('https://gml.noaa.gov/webdata/ccgg/trends/co2/co2_gr_gl.csv','co2_gr_gl.csv')]:
        sh(f'curl -s -o {D}/enso/{f} {u}')
    wk=[]
    for line in open(f'{D}/enso/wksst.txt'):
        m=re.match(r'\s*(\d{2}[A-Z]{3}\d{4})\s+([\d.]+)\s*([-\d.]+)\s+([\d.]+)\s*([-\d.]+)\s+([\d.]+)\s*([-\d.]+)\s+([\d.]+)\s*([-\d.]+)',line)
        if m:
            d=dt.datetime.strptime(m.group(1),'%d%b%Y').date()
            if d.year>=2014: wk.append([d.isoformat(),float(m.group(6)),float(m.group(7))])
    oni=[[p[0],int(p[1]),float(p[3])] for line in open(f'{D}/enso/oni.txt') for p in [line.split()] if len(p)==4 and p[1].isdigit() and int(p[1])>=2014]
    gl=[[int(p[0]),int(p[1]),float(p[3]),float(p[5])] for line in open(f'{D}/enso/co2_mm_gl.csv') for p in [line.strip().split(',')] if p[0].isdigit() and int(p[0])>=2014]
    gr=[[int(p[0]),float(p[1])] for line in open(f'{D}/enso/co2_gr_gl.csv') for p in [line.strip().split(',')] if p[0].isdigit()]
    sh(f'curl -s -o {D}/enso/ch4_mm_gl.csv https://gml.noaa.gov/webdata/ccgg/trends/ch4/ch4_mm_gl.csv')
    gl4=[[int(p[0]),int(p[1]),float(p[3]),float(p[5])] for line in open(f'{D}/enso/ch4_mm_gl.csv') for p in [line.strip().split(',')] if p[0].isdigit() and int(p[0])>=2014]
    phase='El Niño' if oni[-1][2]>=0.5 else 'La Niña' if oni[-1][2]<=-0.5 else 'Neutral'
    json.dump(dict(weekly=wk,oni=oni,global_co2=gl,global_ch4=gl4,growth=gr,latest=dict(week=wk[-1],oni=oni[-1],phase=phase)),open(f'{D}/enso.json','w'))
    # CPC ENSO discussion: status + synopsis
    try:
        txt=http_get('https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso_advisory/ensodisc.shtml').text
        t=html.unescape(re.sub(r'\s+',' ',re.sub('<[^>]+>',' ',txt)))
        st=re.search(r'ENSO Alert System Status: ([^S]*?) Synopsis: (.*?)(?: \w+ [Cc]onditions| During)',t); iss=re.search(r'issued by CLIMATE PREDICTION CENTER/NCEP[^0-9]*?(\d{1,2} \w+ 20\d\d)',t)
        if st: json.dump(dict(status=st.group(1).strip(),synopsis=st.group(2).strip()[:400],issued=iss.group(1) if iss else '',url='https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso_advisory/ensodisc.shtml'),open(f'{D}/outlook.json','w'))
        else: print('CPC outlook: pattern not found; keeping previous')
    except Exception as e: print('CPC outlook failed',e)
def step_sst():
    """GHRSST MUR SST anomaly from GIBS at 0.125 deg: monthly means (every 5th day), WebP images + 1-degree value grid."""
    from PIL import Image
    W='https://gibs.earthdata.nasa.gov/wms/epsg4326/best/wms.cgi?SERVICE=WMS&REQUEST=GetMap&VERSION=1.3.0&CRS=EPSG:4326&BBOX=-90,-180,90,180&FORMAT=image/png&LAYERS=GHRSST_L4_MUR_Sea_Surface_Temperature_Anomalies&WIDTH=2880&HEIGHT=1440'
    os.makedirs('sst_hi',exist_ok=True); os.makedirs(f'{D}/sst',exist_ok=True)
    if not os.path.exists('sst_hi/cmap.xml'): sh('curl -s -o sst_hi/cmap.xml https://gibs.earthdata.nasa.gov/colormaps/v1.3/GHRSST_Sea_Surface_Temperature_Anomalies.xml')
    ents=re.findall(r'<ColorMapEntry rgb="(\d+),(\d+),(\d+)"[^>]*value="\[([-+A-Za-z\d.e]+),([-+A-Za-z\d.e]+)[\)\]]"',open('sst_hi/cmap.xml').read())
    lk={}
    for r,g,b,lo,hi in ents:
        lo=float(lo.replace('INF','1e9')); hi=float(hi.replace('INF','1e9'))
        if lo<-1e8: lo=hi-0.1
        if hi>1e8: hi=lo+0.1
        lk[int(r)*65536+int(g)*256+int(b)]=(lo+hi)/2
    from concurrent.futures import ThreadPoolExecutor
    today=dt.date.today(); days=[]
    for y,m in MONTHS:
        nd=calendar.monthrange(y,m)[1] if (y,m)!=MONTHS[-1] else today.day-2
        days+=[dt.date(y,m,d) for d in range(3,nd+1,5) if dt.date(y,m,d)<=today-dt.timedelta(days=2)]
    def get(d):
        f=f'sst_hi/s_{d}.png'
        if not os.path.exists(f) or os.path.getsize(f)<5000: subprocess.run(['curl','-s','-L','-m','300','--retry','2','-A','Mozilla/5.0 (dashboard-build)','-o',f,f'{W}&TIME={d}'])
        return f if os.path.exists(f) and os.path.getsize(f)>5000 else None
    with ThreadPoolExecutor(8) as ex: list(ex.map(get,days))
    def dec(f):
        im=np.array(Image.open(f).convert('RGBA')); c=im[...,:3].reshape(-1,3).astype(np.int32); keys=c[:,0]*65536+c[:,1]*256+c[:,2]
        u,inv=np.unique(keys,return_inverse=True); v=np.array([lk.get(int(x),np.nan) for x in u],dtype=np.float32)[inv].reshape(im.shape[:2]); v[im[...,3]<128]=np.nan; return v
    def colorize(a):
        stops=np.array([[33,102,172],[146,197,222],[247,247,247],[244,165,130],[178,24,43]],float)
        nan=np.isnan(a); t=np.clip((np.nan_to_num(a)+3)/6,0,1)*4; i=np.clip(np.floor(t),0,3).astype(int); f=(t-i)[...,None]
        rgb=stops[i]*(1-f)+stops[np.minimum(i+1,4)]*f; al=np.where(nan,0,225).astype(np.uint8); return np.dstack([rgb.astype(np.uint8),al])
    out=[]
    for y,m in MONTHS:
        vs=[]
        for d in [d for d in days if (d.year,d.month)==(y,m)]:
            f=get(d)
            if f:
                try: vs.append(dec(f))
                except Exception: pass
        vs=[v for v in vs if np.isfinite(v).mean()>0.05]
        if not vs: print('SST: no images for',y,m); continue
        a=np.nanmean(np.stack(vs),axis=0); a1=np.nanmean(a.reshape(180,8,360,8),axis=(1,3)); n34=float(np.nanmean(a1[85:95,10:60]))
        fn=f'{D}/sst/anom_{y}-{m:02d}.webp'; Image.fromarray(colorize(a),'RGBA').resize((1440,720),Image.BILINEAR).save(fn,'WEBP',quality=72,method=6)
        out.append(dict(date=f'{y}-{m:02d}',partial=(y,m)==MONTHS[-1],ndays=len(vs),mean=float(np.nanmean(a1)),nino34=n34,b64=base64.b64encode(np.where(np.isnan(a1),-128,np.clip(np.round(np.nan_to_num(a1,nan=-99)*20),-127,127)).astype(np.int8).tobytes()).decode(),file=os.path.basename(fn)))
        print('SST',y,m,len(vs),round(n34,2),flush=True)
    json.dump(dict(ny=180,nx=360,scale=20,months=out),open(f'{D}/sst.json','w'))
def step_registries():
    """FLUXNET2015 / FLUXNET-CH4 (AmeriFlux site API + site pages), TCCON (tccondata.org), COCCON (KIT repository page)."""
    from concurrent.futures import ThreadPoolExecutor
    UA={'User-Agent':'Mozilla/5.0 (dashboard-build)'}
    # --- FLUXNET
    lists={n:http_get(f'https://amfcdn.lbl.gov/api/v1/site_display/FLUXNET/{n}',headers=UA).json() for n in ['FLUXNET2015','FLUXNET-CH4']}
    ids=sorted(set(x['SITE_ID'] for L in lists.values() for x in L)); os.makedirs('flux_pages',exist_ok=True)
    def get(sid):
        f=f'flux_pages/{sid}.html'
        if not os.path.exists(f) or os.path.getsize(f)<5000: subprocess.run(['curl','-s','-m','60','-A','Mozilla/5.0','-o',f,f'https://fluxnet.org/sites/siteinfo/{sid}'])
    with ThreadPoolExecutor(8) as ex: list(ex.map(get,ids))
    def parse(sid):
        f=f'flux_pages/{sid}.html'
        if not os.path.exists(f) or os.path.getsize(f)<5000: return {}
        t=html.unescape(re.sub(r'\s+',' ',re.sub('<[^>]+>','|',open(f).read())))
        def grab(key,n=120):
            i=t.find(key)
            if i<0: return ''
            parts=[q.strip() for q in t[i+len(key):i+len(key)+n].split('|') if q.strip()]; return parts[0] if parts else ''
        pi=grab('PI:'); years=grab('Years Data Collected:'); elev=grab('Elevation(m):'); clim=grab('Climate Koeppen:')
        m=re.search(r'(\d{4})\s*-\s*(Present|\d{4})',years)
        return dict(pi=pi[:60],began=m.group(1) if m else '',end=m.group(2) if m else '',active=(m.group(2)=='Present') if m else None,elev=elev[:8],climate=clim.split('(')[0].strip()[:6])
    meta={sid:parse(sid) for sid in ids}
    IGBP={'ENF':'Evergreen needleleaf forest','EBF':'Evergreen broadleaf forest','DNF':'Deciduous needleleaf forest','DBF':'Deciduous broadleaf forest','MF':'Mixed forest','CSH':'Closed shrubland','OSH':'Open shrubland','WSA':'Woody savanna','SAV':'Savanna','GRA':'Grassland','WET':'Permanent wetland','CRO':'Cropland','URB':'Urban','CVM':'Cropland/natural mosaic','SNO':'Snow and ice','BSV':'Barren','WAT':'Water'}
    flux={}
    for n,L in lists.items():
        rows=[]
        for x in L:
            m=meta.get(x['SITE_ID'],{}); loc=x.get('GRP_LOCATION',{})
            try: lat=float(loc['LOCATION_LAT']); lon=float(loc['LOCATION_LONG'])
            except Exception: continue
            rows.append(dict(id=x['SITE_ID'],name=x['SITE_NAME'],country=x.get('COUNTRY',''),lat=round(lat,4),lon=round(lon,4),igbp=x.get('IGBP',''),veg=IGBP.get(x.get('IGBP',''),x.get('IGBP','')),years=x.get('CCBY4_0',''),pi=m.get('pi',''),began=m.get('began') or x.get('TOWER_BEGAN',''),end=m.get('end',''),active=m.get('active'),elev=m.get('elev') or loc.get('LOCATION_ELEV',''),climate=m.get('climate',''),url=x.get('URL_AMERIFLUX','')))
        flux[n]=rows
    json.dump(flux,open(f'{D}/flux.json','w')); print('FLUXNET',{k:len(v) for k,v in flux.items()})
    # --- TCCON
    sites=http_get('https://tccondata.org/3a-std-public/tccon-site-locations.json',headers=UA).json()
    home=html.unescape(re.sub(r'\s+',' ',re.sub('<[^>]+>','|',http_get('https://tccondata.org/',headers=UA).text)))
    latest={m.group(1):(m.group(2),m.group(3)) for m in re.finditer(r'\[([a-z]+\d\d)\][ |/]*(\d{4}-\d{2}-\d{2})[ |/]*(\d{4}-\d{2}-\d{2})',home)}
    tc=[]
    for x in sites:
        nm=re.sub(r'[^a-z0-9]','',x['name'].lower()); nm=nm if re.search(r'\d\d$',nm) else nm+'01'
        key=nm if nm in latest else next((k for k in latest if k.startswith(x['site_id']+'0')),None)
        st,en=latest.get(key,(x['start_date'],x['end_date'] or '')); en=en or x['end_date'] or ''
        active=(x['end_date'] is None) and (en>=(dt.date.today()-dt.timedelta(days=400)).isoformat() if en else True)
        tc.append(dict(id=x['site_id'],name=x['name'],location=x['location'],lat=x['latitude'],lon=x['longitude'],start=x['start_date'],latest=en,active=active,url='https://tccondata.org/'))
    # --- COCCON
    page=http_get('https://www.coccon.kit.edu/72.php',headers=UA).text; cc=[]
    for tb in re.findall(r'<table.*?</table>',page,re.S):
        rows=[[html.unescape(re.sub('<[^>]+>',' ',c)) for c in re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>',r,re.S)] for r in re.findall(r'<tr.*?</tr>',tb,re.S)]
        hdr=[re.sub(r'\s+',' ',c).strip() for c in rows[0]] if rows else []
        if not hdr or 'Coordinates' not in hdr: continue
        kind='operational' if hdr[0]=='COCCON Site' else 'spain' if 'Spain' in hdr[0] else 'campaign'
        for r in rows[1:]:
            if len(r)<4: continue
            c=[re.sub(r'\s+',' ',q).strip() for q in r]
            m=re.search(r'Lat\s*=\s*(-?[\d.,]+)[°]?.*?Lon\s*=\s*(-?[\d.,]+)',c[3])
            if not m: continue
            name=c[0]; dl=c[4] if len(c)>4 else ''; yrs=re.findall(r'(20\d\d)-\d\d-\d\d',dl); snm=re.search(r'SN\d+',c[2])
            cc.append(dict(id=re.sub(r'[^A-Za-z]','',name.split(',')[0])[:12]+'-'+(snm.group(0) if snm else ''),name=name.split('(')[0].strip(),country=(name.split(',')[-1].strip() if ',' in name else ''),lat=round(float(m.group(1).replace(',','.')),3),lon=round(float(m.group(2).replace(',','.')),3),inst=c[1],instrument=c[2][:40],kind=kind,period=f"{min(yrs)}–{max(yrs)}" if yrs else '',data=bool(dl.strip())))
    order={'operational':0,'spain':1,'campaign':2}; seen=set(); ccu=[]
    for x in sorted(cc,key=lambda x:order[x['kind']]):
        k=(x['name'].lower(),x['instrument'][:6])
        if k in seen: continue
        seen.add(k); ccu.append(x)
    import collections; cnt=collections.Counter(x['id'] for x in tc); nn={}
    for x in tc:
        if cnt[x['id']]>1: nn[x['id']]=nn.get(x['id'],0)+1; x['id']=f"{x['id']}{nn[x['id']]:02d}"
    cnt2=collections.Counter(x['id'] for x in ccu); n2={}
    for x in ccu:
        if cnt2[x['id']]>1: n2[x['id']]=n2.get(x['id'],0)+1; x['id']=f"{x['id']}-{x['kind'][0]}{n2[x['id']]}"
    json.dump(dict(TCCON=tc,COCCON=ccu),open(f'{D}/col.json','w')); print('TCCON',len(tc),'COCCON',len(ccu))
    # --- WAFNET (West African Flux Network): the JSON behind its Sites page
    w=http_get('https://wafnet-351317.gitlab.io/data/sites.json').json(); CC={'Bénin':'Benin','Burkina-Faso':'Burkina Faso','Sénégal':'Senegal'}; wa=[]
    for country,L in w.items():
        for x in L:
            det=re.sub(r'\s+',' ',x.get('details') or '').strip(); yr=re.search(r'(?:settled|established|set up|installed|since|started)\D{0,20}((?:19|20)\d\d)',det)
            la,lo=x['coordinates']['latitude'],x['coordinates']['longitude']
            near=[f['id'] for n in flux for f in flux[n] if abs(f['lat']-la)<0.03 and abs(f['lon']-lo)<0.03]
            wa.append(dict(id=re.sub(r'[^A-Za-z0-9]','',x['name'])[:16],name=x['name'],country=CC.get(country,country),lat=round(la,5),lon=round(lo,5),desc=x.get('description') or '',
                details=det[:420]+('…' if len(det)>420 else ''),contacts=[c['name'] for c in x.get('contact',[]) if c.get('name')],active=x.get('is_active'),began=yr.group(1) if yr else '',fluxnet=near[0] if near else ''))
    json.dump(wa,open(f'{D}/wafnet.json','w'),ensure_ascii=False); print('WAFNET',len(wa))
    # --- MexFlux: site table on /sites/ + coordinates from the embedded plotly site map
    pg_=http_get('https://mexflux.gitlab.io/sites/').text; mp=http_get('https://mexflux.gitlab.io/mexflux_site_map_2024.html').text
    tb=re.findall(r'<table.*?</table>',pg_,re.S)[0]
    rows=[[html.unescape(re.sub('<[^>]+>','',c)).strip() for c in re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>',r,re.S)] for r in re.findall(r'<tr.*?</tr>',tb,re.S)]
    hdr=rows[0]; tab=[dict(zip(hdr,r)) for r in rows[1:] if len(r)>=6]; co={}
    for m in re.finditer(r'\{"lat":\[([^\]]*)\],"lon":\[([^\]]*)\],"marker".*?"text":\[(.*?)\](?:,|\})',mp,re.S):
        for la,lo,tx in zip(json.loads('['+m.group(1)+']'),json.loads('['+m.group(2)+']'),json.loads('['+m.group(3)+']')):
            sid=re.search(r'Site ID:\s*(\S+)',html.unescape(tx))
            if sid: co[sid.group(1).upper()]=(la,lo)
    fids={f['id'].upper() for n in flux for f in flux[n]}; mx=[]
    for x in tab:
        raw=x['Site ID']; key=raw.upper()
        if key not in co: continue
        sid='MX-'+raw.split('-',1)[1] if '-' in raw else raw
        yrs=x['years']; rng=re.findall(r'(\d{4})',yrs); op=bool(re.search(r'\d{4}\s*-\s*\)',yrs)); data=x.get('Data at','')
        mx.append(dict(id=sid,name=x['Site name'],country='Mexico',lat=round(co[key][0],5),lon=round(co[key][1],5),pi=x['PI'],veg=x['Veg type'],years=yrs,began=rng[0] if rng else '',end='' if op else (rng[-1] if rng else ''),active=op,data=data,fluxnet=sid if sid.upper() in fids else '',url=f'https://ameriflux.lbl.gov/sites/siteinfo/{sid}' if 'ameri' in data.lower() else ''))
    json.dump(mx,open(f'{D}/mexflux.json','w'),ensure_ascii=False); print('MexFlux',len(mx))
def step_socat():
    """SOCAT monthly 1-degree gridded fCO2 (annual release) -> 4-degree cells with monthly series since 2010."""
    import netCDF4 as nc, zipfile, glob
    os.makedirs('socat',exist_ok=True)
    if not glob.glob('socat/*.nc'):
        sh('curl -sL -m 900 -o socat/monthly.nc.zip https://socat.info/socat_files/v2026/SOCATv2026_tracks_gridded_monthly.nc.zip')
        zipfile.ZipFile('socat/monthly.nc.zip').extractall('socat')
    d=nc.Dataset(glob.glob('socat/*.nc')[0]); t=d.variables['tmnth']; dates=nc.num2date(t[:],t.units); i0=[i for i,x in enumerate(dates) if x.year>=2010][0]
    lat=d.variables['ylat'][:]; lon=d.variables['xlon'][:]
    f=np.ma.filled(d.variables['fco2_ave_weighted'][i0:].astype(np.float32),np.nan); n=np.ma.filled(d.variables['fco2_count_nobs'][i0:],0).astype(np.float32)
    C=4; out=[]
    for iy in range(180//C):
        for ix in range(360//C):
            sub=f[:,iy*C:(iy+1)*C,ix*C:(ix+1)*C]; subn=n[:,iy*C:(iy+1)*C,ix*C:(ix+1)*C]
            w=np.where(np.isfinite(sub),subn,0); sm=np.where(np.isfinite(sub),sub*subn,0); tot=w.sum(axis=(1,2)); m=np.where(tot>0,sm.sum(axis=(1,2))/np.maximum(tot,1),np.nan)
            if np.isfinite(m).sum()<36: continue
            ser=[(int(dates[i0+k].year),int(dates[i0+k].month),round(float(m[k]),1)) for k in range(len(m)) if np.isfinite(m[k]) and 100<=m[k]<=1500]
            if len(ser)<36: continue
            clat=float(lat[iy*C:(iy+1)*C].mean()); clon=float(lon[ix*C:(ix+1)*C].mean())
            out.append(dict(id=f"S{iy:02d}{ix:02d}",name=f"SOCAT cell {abs(clat):.0f}°{'N' if clat>=0 else 'S'} {abs(clon):.0f}°{'E' if clon>=0 else 'W'}",net='SOCAT',country='',lat=round(clat,2),lon=round(clon,2),nmonths=int(np.isfinite(m).sum()),nobs=int(tot.sum()),vars={'fco2':metrics(ser)}))
    json.dump(out,open(f'{D}/socat.json','w')); print('SOCAT cells',len(out))
def step_cards():
    """Headline indicator cards: ERA5 daily global temperature + NOAA global CO2/CH4/N2O and Mauna Loa weekly CO2."""
    os.makedirs(f'{D}/cards',exist_ok=True)
    for name,url in [('t2m.csv','https://sites.ecmwf.int/data/climatepulse/data/series/era5_daily_series_2t_global.csv'),
                     ('co2_gl.csv','https://gml.noaa.gov/webdata/ccgg/trends/co2/co2_mm_gl.csv'),('ch4_gl.csv','https://gml.noaa.gov/webdata/ccgg/trends/ch4/ch4_mm_gl.csv'),
                     ('n2o_gl.csv','https://gml.noaa.gov/webdata/ccgg/trends/n2o/n2o_mm_gl.csv'),('co2_wk_mlo.csv','https://gml.noaa.gov/webdata/ccgg/trends/co2/co2_weekly_mlo.csv')]:
        r=http_get(url); r.raise_for_status(); open(f'{D}/cards/{name}','w').write(r.text)
    sh(f'{sys.executable} cards.py {D}/cards {D}/cards.json')
def step_fires():
    """VIIRS 375 m active fires, last 24 h, from NASA FIRMS (Suomi-NPP, NOAA-20, NOAA-21)."""
    pts=[]; got=0
    for u in ('https://firms.modaps.eosdis.nasa.gov/data/active_fire/suomi-npp-viirs-c2/csv/SUOMI_VIIRS_C2_Global_24h.csv',
              'https://firms.modaps.eosdis.nasa.gov/data/active_fire/noaa-20-viirs-c2/csv/J1_VIIRS_C2_Global_24h.csv',
              'https://firms.modaps.eosdis.nasa.gov/data/active_fire/noaa-21-viirs-c2/csv/J2_VIIRS_C2_Global_24h.csv'):
        try: r=http_get(u,timeout=180)
        except RuntimeError as e: print('FIRMS:',e); continue
        if r.status_code!=200 or not r.text.startswith('latitude,'): print('FIRMS: unusable response from',u.split('/')[-1],r.status_code); continue
        got+=1
        for row in csv.DictReader(io.StringIO(r.text)):
            if row['confidence']=='low': continue
            pts.append((float(row['latitude']),float(row['longitude']),float(row['frp']),row['daynight']=='D',row['acq_date']))
    if not pts: raise RuntimeError('FIRMS: no fire detections downloaded; keeping the previous 24-hour fires')
    a=np.empty((len(pts),3),np.int16); a[:,0]=np.round([p[0]*100 for p in pts]); a[:,1]=np.round([p[1]*100 for p in pts]); a[:,2]=np.clip(np.round([p[2] for p in pts]),0,32000)
    json.dump(dict(n=len(pts),dates=sorted(set(p[4] for p in pts)),sats=got,b64=base64.b64encode(a.tobytes()).decode(),day=int(sum(p[3] for p in pts))),open(f'{D}/fires.json','w'))
    print('FIRMS:',len(pts),'detections from',got,'satellites')

# ---------------- grid JSONs from the npy outputs of the reference scripts ----------------
def _b16(a): return base64.b64encode(np.where(np.isnan(a),-32768,np.clip(np.round(a*10),-32000,32000)).astype(np.int16).tobytes()).decode()
def step_grids():
    # GEOS-CF PM2.5: v2m_/v2h_ (current) and v1_ (baseline) npy from geoscf_fetch2.py in geoscf/
    def _stack(fs): return np.nanmean(np.stack([np.load(f) for f in fs]),axis=0) if fs else None
    base={m:_stack([f'geoscf/v1_{y}-{m:02d}.npy' for y in range(2021,2026) if os.path.exists(f'geoscf/v1_{y}-{m:02d}.npy')]) for m in range(1,13)}
    out=[]
    for y,m in MONTHS:
        f=next((f for f in (f'geoscf/v2m_{y}-{m:02d}.npy',f'geoscf/v2h_{y}-{m:02d}.npy') if os.path.exists(f)),None)
        if not f or base[m] is None: continue
        a=np.load(f)[::-1]; an=a-base[m][::-1]
        out.append(dict(date=f'{y}-{m:02d}',src='v2',partial=(y,m)==MONTHS[-1],mean=float(np.nanmean(a)),manom=float(np.nanmean(an)),abs=_b16(a),anom=_b16(an)))
    if out: json.dump(dict(ny=91,nx=180,months=out),open(f'{D}/pm.json','w'))
    print('pm',len(out))
    # AIRS CO (airs/a_*.npy, 360x720) -> 1.5 deg
    def co_m(y,m):
        f=f'airs/a_{y}-{m:02d}.npy'
        return np.nanmean(np.load(f).reshape(120,3,240,3),axis=(1,3)) if os.path.exists(f) else None
    co=[]
    for y,m in MONTHS:
        cur=co_m(y,m); bl=[b for b in (co_m(yy,m) for yy in range(y-5,y)) if b is not None]
        if cur is None or len(bl)<3 or np.isfinite(cur).mean()<0.2: continue   # skip months with (almost) no AIRS data yet
        an=cur-np.nanmean(np.stack(bl),axis=0)
        co.append(dict(date=f'{y}-{m:02d}',partial=(y,m)>=MONTHS[-2],mean=float(np.nanmean(cur)),manom=float(np.nanmean(an)),nbase=len(bl),abs=base64.b64encode(np.where(np.isnan(cur),0,np.clip(np.round(cur),1,255)).astype(np.uint8).tobytes()).decode(),anom=base64.b64encode(np.where(np.isnan(an),-128,np.clip(np.round(an),-127,127)).astype(np.int8).tobytes()).decode()))
    if co: json.dump(dict(ny=120,nx=240,months=co),open(f'{D}/co.json','w'))
    print('co',len(co))
    # monthly fires (firesm/g_YYYY-MM-DD.npy, 180x360 counts) -> 2 deg, scaled to full month
    def fm(y,m):
        fs=sorted(glob.glob(f'firesm/g_{y}-{m:02d}-*.npy'))
        if not fs: return None
        nd=calendar.monthrange(y,m)[1]; g=sum(np.load(f) for f in fs).astype(float)*(nd/len(fs))
        return g.reshape(90,2,180,2).sum(axis=(1,3))
    fo=[]
    for y,m in MONTHS:
        cur=fm(y,m); bl=[b for b in (fm(yy,m) for yy in range(y-5,y)) if b is not None]
        if cur is None or len(bl)<3: continue
        an=cur-np.mean(bl,axis=0); enc=lambda a: base64.b64encode(np.clip(np.round(a),-32000,32000).astype(np.int16).tobytes()).decode()
        fo.append(dict(date=f'{y}-{m:02d}',partial=(y,m)==MONTHS[-1],total=int(cur.sum()),manom=float(an.mean()),abs=enc(cur),anom=enc(an)))
    if fo: json.dump(dict(ny=90,nx=180,months=fo),open(f'{D}/firem.json','w'))
    print('firem',len(fo))
def replace_image_blocks(page):
    """Swap the MODIS (ndvi_hi/) and Sentinel-3 (data/s3ndvi/) anomaly images and their meta into the page."""
    from PIL import Image
    t=open(page).read()
    def b64img(path,webp):
        if webp:
            w=path.replace('.png','.webp')
            if not os.path.exists(w): Image.open(path).convert('RGBA').save(w,'WEBP',quality=75,method=4)
            return 'data:image/webp;base64,'+base64.b64encode(open(w,'rb').read()).decode()
        return 'data:image/png;base64,'+base64.b64encode(open(path,'rb').read()).decode()
    sst_meta=None
    if os.path.exists(f'{D}/sst.json'):
        sj=json.load(open(f'{D}/sst.json')); sst_meta=f'{D}/sst_imgmeta.json'; json.dump([dict(file=c['file']) for c in sj['months']],open(sst_meta,'w'))
    for meta_file,folder,sid,did,webp in (('ndvi_hi/meta.json','ndvi_hi','ndvi-img','d-ndvi',True),(f'{D}/s3ndvi/meta.json',f'{D}/s3ndvi','s3-img','d-s3',False),(sst_meta or 'none','{D}/sst','sst-img',None,True)):
        if did is None:
            if not meta_file or not os.path.exists(meta_file): continue
            meta=json.load(open(meta_file)); t=re.sub(rf'<script id="{sid}-\d+" type="text/plain">.*?</script>\n?','',t,flags=re.S)
            blocks=[f'<script id="{sid}-{i}" type="text/plain">{b64img(os.path.join(f"{D}/sst",m["file"]),True)}</script>' for i,m in enumerate(meta)]
            t=re.sub(r'(<script id="d-sst" type="application/json" data-gz="1">.*?</script>)',lambda mm:mm.group(1)+'\n'+'\n'.join(blocks),t,flags=re.S); continue
        if not os.path.exists(meta_file): print('missing',meta_file); continue
        meta=json.load(open(meta_file)); keep=[]
        cur=len(re.findall(rf'<script id="{sid}-\d+"',t))
        if len(meta)<min(6,cur): print(f'{sid}: only {len(meta)} months built (page has {cur}); keeping existing images'); continue
        t=re.sub(rf'<script id="{sid}-\d+" type="text/plain">.*?</script>\n?','',t,flags=re.S)
        blocks=[]
        for i,m in enumerate(meta):
            blocks.append(f'<script id="{sid}-{i}" type="text/plain">{b64img(os.path.join(folder,m["file"]),webp)}</script>')
            keep.append({k:v for k,v in m.items() if k!='file'})
        t=re.sub(rf'<script id="{did}" type="application/json">.*?</script>',lambda mm:f'<script id="{did}" type="application/json">'+safe_json(keep,did)+'</script>\n'+'\n'.join(blocks),t,flags=re.S)
    open(page,'w').write(t)

PAGE='../dashboard-single.html' if os.path.exists('../dashboard-single.html') else '../index.html'
def step_assemble():
    """Rebuild the grid layers, then replace the page's data and image blocks in place (dashboard-single.html)."""
    step_grids()
    replace_data_blocks(PAGE)
    replace_image_blocks(PAGE)
    print('%s %.2f MB'%(PAGE,os.path.getsize(PAGE)/1e6))
def _clean(o,path,bad):
    if isinstance(o,float) and not math.isfinite(o): bad.append(path); return None
    if isinstance(o,dict): return {k:_clean(v,f'{path}.{k}',bad) for k,v in o.items()}
    if isinstance(o,list): return [_clean(v,f'{path}[{i}]',bad) for i,v in enumerate(o)]
    return o
def safe_json(obj,name=''):
    """JSON with NaN/Infinity replaced by null: Python writes NaN, which browsers cannot parse (one NaN stops the page loading)."""
    bad=[]; o=_clean(obj,name,bad)
    if bad: print(f'{name or "block"}: {len(bad)} non-finite values replaced by null, e.g. {bad[:3]}')
    return json.dumps(o,ensure_ascii=False,separators=(',',':'),allow_nan=False)
def latest_of(id_,o):
    """Latest date a data block covers, used so an older cached file can never replace newer data in the page."""
    if id_=='d-fires': return max(o.get('dates') or ['']) or None
    if id_=='d-enso': return o['weekly'][-1][0]
    if id_=='d-oco2': return o['cycles'][-1]['end']
    if id_ in ('d-pm','d-co','d-firem','d-sst','d-ndvi2'): return o['months'][-1]['date']
    if id_=='d-st': return max(max(tuple(d['latest'][:2]) for d in s_['vars'].values()) for L in o.values() for s_ in L if s_['vars'])
    return None
def replace_data_blocks(page):
    t=open(page).read()
    def gz(obj): return base64.b64encode(gzip.compress(safe_json(obj).encode(),9)).decode()
    blocks={'d-st':f'{D}/stations.json','d-oco2':f'{D}/oco2_fwd.json','d-enso':f'{D}/enso.json','d-fires':f'{D}/fires.json','d-pm':f'{D}/pm.json','d-co':f'{D}/co.json','d-firem':f'{D}/firem.json','d-ndvi2':f'{D}/ndvi2.json','d-sst':f'{D}/sst_nofile.json'}
    if os.path.exists(f'{D}/sst.json'):
        sj=json.load(open(f'{D}/sst.json')); [c.pop('file',None) for c in sj['months']]; json.dump(sj,open(f'{D}/sst_nofile.json','w'))
    if os.path.exists(f'{D}/flux.json'):
        fj=json.load(open(f'{D}/flux.json'))
        if all(len(v)>50 for v in fj.values()): t=re.sub(r'<script id="d-flux" type="application/json" data-gz="1">.*?</script>',lambda m:'<script id="d-flux" type="application/json" data-gz="1">'+gz(fj)+'</script>',t,flags=re.S)
    if os.path.exists(f'{D}/col.json'):
        cj=json.load(open(f'{D}/col.json'))
        if len(cj.get('TCCON',[]))>20 and len(cj.get('COCCON',[]))>20: t=re.sub(r'<script id="d-col" type="application/json">.*?</script>',lambda m:'<script id="d-col" type="application/json">'+safe_json(cj,'d-col')+'</script>',t,flags=re.S)
    if os.path.exists(f'{D}/wafnet.json'):
        wj=json.load(open(f'{D}/wafnet.json'))
        if len(wj)>=10: t=re.sub(r'<script id="d-wafnet" type="application/json">.*?</script>',lambda m:'<script id="d-wafnet" type="application/json">'+safe_json(wj,'d-wafnet')+'</script>',t,flags=re.S)
    if os.path.exists(f'{D}/mexflux.json'):
        mj=json.load(open(f'{D}/mexflux.json'))
        if len(mj)>=20: t=re.sub(r'<script id="d-mexflux" type="application/json">.*?</script>',lambda m:'<script id="d-mexflux" type="application/json">'+safe_json(mj,'d-mexflux')+'</script>',t,flags=re.S)
    if os.path.exists(f'{D}/cards.json'):
        t=re.sub(r'<script id="d-cards" type="application/json">.*?</script>',lambda m:'<script id="d-cards" type="application/json">'+safe_json(json.load(open(f'{D}/cards.json')),'d-cards')+'</script>',t,flags=re.S)
    if os.path.exists(f'{D}/outlook.json'):
        t=re.sub(r'<script id="d-outlook" type="application/json">.*?</script>',lambda m:'<script id="d-outlook" type="application/json">'+safe_json(json.load(open(f'{D}/outlook.json')),'d-outlook')+'</script>',t,flags=re.S)
    for id_,f in blocks.items():
        if not os.path.exists(f): print('missing',f); continue
        obj=json.load(open(f)); main=obj.get('cycles') or obj.get('months') or (obj if isinstance(obj,list) else obj)
        if id_=='d-oco2':
            mm=re.search(r'<script id="d-oco2" type="application/json" data-gz="1">(.*?)</script>',t,re.S)
            if mm:
                old={c['end']:c for c in json.loads(gzip.decompress(base64.b64decode(mm.group(1))))['cycles']}
                merged=[]
                for c in obj['cycles']:
                    o=old.get(c['end'])
                    merged.append(o if (o and o.get('days',0)>c.get('days',0) and o.get('b64') and len(base64.b64decode(o['b64']))==2*obj['nx']*obj['ny']) else c)
                obj['cycles']=merged
        if isinstance(main,(list,dict)) and len(main)==0: print('empty, skipped',f); continue
        if id_=='d-fires' and (not obj.get('n') or not obj.get('dates')): print('d-fires: no detections in the new file; kept the page version'); continue
        if id_=='d-enso' and not obj.get('weekly'): print('d-enso: no weekly data; kept the page version'); continue
        mo=re.search(rf'<script id="{id_}" type="application/json" data-gz="1">(.*?)</script>',t,re.S)
        if mo:
            try: od,nd=latest_of(id_,json.loads(gzip.decompress(base64.b64decode(mo.group(1))))),latest_of(id_,obj)
            except Exception: od=nd=None
            if od and nd and nd<od: print(f'{id_}: new data end {nd} is older than the page ({od}); kept the page version'); continue
        t=re.sub(rf'<script id="{id_}" type="application/json" data-gz="1">.*?</script>',lambda m:f'<script id="{id_}" type="application/json" data-gz="1">'+gz(obj)+'</script>',t,flags=re.S)
    t=re.sub(r'(Snapshot )\d+ \w+ \d{4}',rf'\g<1>{SNAPSHOT}',t)
    open(page,'w').write(t); print('wrote',page)
def step_compose():
    """Build dashboard-single.html and index.html from src/page.html (code) + data/ (data blocks)."""
    sh(f'{sys.executable} compose.py ..')
def step_test():
    sh(f'{sys.executable} test_page.py {PAGE}')
def step_split():
    # GitHub Pages copy: shell + data/.  The single-file page is kept as ../dashboard-single.html for the claude.ai artifact.
    if PAGE!='../dashboard-single.html':
        import shutil; shutil.copy('../index.html','../dashboard-single.html')
    sh(f'{sys.executable} split_page.py ../dashboard-single.html ..')
    import subprocess as _sp, time as _t
    srv=_sp.Popen([sys.executable,'-m','http.server','8765'],cwd='..',stdout=_sp.DEVNULL,stderr=_sp.DEVNULL); _t.sleep(2)
    try: sh(f'{sys.executable} test_page.py http://localhost:8765/index.html')   # the page as GitHub Pages serves it
    finally: srv.terminate()
    # the page code must still match src/page.html (code changes belong in src/, never in the generated files)
    blk=re.compile(r'<script id="([^"]+)" type="(application/json|text/plain)"( data-gz="1")?>(.*?)</script>',re.S)
    strip=lambda x: blk.sub(lambda m:f'<script id="{m.group(1)}" type="{m.group(2)}"{m.group(3) or ""}></script>',x)
    if os.path.exists('../src/page.html') and strip(open('../dashboard-single.html').read())!=open('../src/page.html').read():
        print('::warning::dashboard-single.html code differs from src/page.html - edit src/page.html, not the generated file')

if __name__=='__main__':
    globals()['step_'+sys.argv[1]]()
